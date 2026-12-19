import asyncio
import logging
import threading
import time
import uuid
from typing import Any, List, Optional, Union

import httpx
import litellm
from arthur_common.models.llm_model_providers import ModelProvider
from fastapi import HTTPException
from litellm import completion_cost, model_cost_map_url
from litellm.litellm_core_utils.get_model_cost_map import (
    ModelCostMapReloadUnavailable,
    get_model_cost_map_source_info,
    refetch_model_cost_map,
)
from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
from litellm.types.utils import (
    ModelResponse,
    TextCompletionResponse,
    TokenCountResponse,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.status import HTTP_413_CONTENT_TOO_LARGE

from repositories.organizations_repository import (
    enforce_token_quota,
    record_org_token_usage,
)

logger = logging.getLogger(__name__)


class LLMModelResponse(BaseModel):
    # NOTE: We use arbitrary_types_allowed=True here to allow the response parameter to be the non-pydantic types ModelResponse/CustomStreamWrapper
    model_config = ConfigDict(arbitrary_types_allowed=True)

    response: Union[ModelResponse, CustomStreamWrapper] = Field(
        ...,
        description="The raw response from litellm",
    )
    structured_output_response: Optional[BaseModel] = Field(
        None,
        description="The structured output base model response from the model",
    )
    cost: Optional[str] = Field(None, description="The cost of the model response")


class ModelCostMapEntry(BaseModel):
    """The fields of a LiteLLM price map entry that the model list is built from."""

    mode: Optional[str] = None
    litellm_provider: Optional[str] = None


def supported_models(model_cost_map: dict[str, Any]) -> dict[str, list[str]]:
    models: dict[str, list[str]] = {}
    for model_name, cost_config in model_cost_map.items():
        # a malformed entry can't be listed, and must not fail the refresh
        try:
            entry = ModelCostMapEntry.model_validate(cost_config)
        except ValidationError:
            continue

        # only support chat based models for now
        if entry.mode != "chat":
            continue

        # neither can an entry without a provider
        provider = entry.litellm_provider
        if not provider:
            continue

        # filter out ft models for openai, they aren't usable
        if provider == ModelProvider.OPENAI and litellm.is_openai_finetune_model(
            model_name,
        ):
            continue

        # Normalize all vertex_ai variants (vertex_ai-language-models, vertex_ai-anthropic_models, etc.)
        # to single "vertex_ai" key for consistent lookup
        if provider.startswith("vertex_ai"):
            provider = "vertex_ai"

        model_name = model_name.replace(f"{provider}/", "")

        if provider not in models:
            models[provider] = []
        models[provider].append(model_name)
    return models


# LiteLLM loads its price map on import; the model list comes from that same map.
_supported_models_source: dict[str, Any] = litellm.model_cost
SUPPORTED_TEXT_MODELS = supported_models(_supported_models_source)
# Held while the list and its source are replaced, so the two always name the same map.
_supported_models_lock = threading.Lock()


def _rebuild_supported_text_models() -> None:
    """Rebuild SUPPORTED_TEXT_MODELS if litellm.model_cost is not the map it was built
    from. The caller holds _supported_models_lock.
    """
    global SUPPORTED_TEXT_MODELS, _supported_models_source
    model_cost = litellm.model_cost
    if model_cost is _supported_models_source:
        return
    try:
        SUPPORTED_TEXT_MODELS = supported_models(model_cost)
    except Exception as e:
        logger.warning(
            "Failed to rebuild the model list from LiteLLM's price map, keeping the "
            f"current one: {str(e)}",
        )
    # recorded after the list is replaced, so a caller that sees the new source gets the
    # new list; recorded after a failed build too, so it is not retried on every call
    _supported_models_source = model_cost


def get_supported_text_models() -> dict[str, list[str]]:
    """SUPPORTED_TEXT_MODELS, rebuilt first if LiteLLM has swapped its price map since the
    list was built. LiteLLM swaps it on its own when the download fails during engine
    start-up and its background retry then succeeds.
    """
    if litellm.model_cost is not _supported_models_source:
        with _supported_models_lock:
            _rebuild_supported_text_models()
    return SUPPORTED_TEXT_MODELS


def refresh_models_and_prices() -> None:
    """Reload LiteLLM's price map, and from that one download replace both the prices
    cost calculation reads (litellm.model_cost) and SUPPORTED_TEXT_MODELS. A failed or
    invalid download leaves both as they were. With LITELLM_LOCAL_MODEL_COST_MAP or
    LITELLM_OFFLINE_MODE set, LiteLLM reloads its bundled map without a network call.
    """
    # Held across the reload: LiteLLM swaps litellm.model_cost in one assignment, then
    # re-applies register_model overrides to the new map in place, and a list built in
    # between would miss them. Reads only wait for it once the map has been swapped.
    with _supported_models_lock:
        result = asyncio.run(refetch_model_cost_map(url=model_cost_map_url))
        if isinstance(result, ModelCostMapReloadUnavailable):
            logger.warning(
                "Failed to refresh LLM prices and model list, keeping the current ones: "
                f"{result.reason}",
            )
            return
        _rebuild_supported_text_models()
    source = get_model_cost_map_source_info()["url"] or "the list bundled with LiteLLM"
    logger.info(f"Refreshed LLM prices and model list from {source}")


def refresh_models_periodically() -> None:
    while True:
        try:
            time.sleep(8 * 60 * 60)  # 8 hours in seconds
            refresh_models_and_prices()
        except Exception as e:
            logger.warning(f"Failed to refresh LLM prices and model list {str(e)}")


# Start background thread to refresh models and prices
refresh_thread = threading.Thread(target=refresh_models_periodically, daemon=True)
refresh_thread.start()


def get_static_catalog(provider: ModelProvider) -> List[str] | None:
    """The models LiteLLM knows for a provider, needing no credentials. None when the
    provider has no static catalog and must be queried (e.g. vLLM).
    """
    return get_supported_text_models().get(provider)


# What a user of the chat is told; the API's own detail names the model instead
PROMPT_TOO_LONG_DETAIL = (
    "The request is too long for the model to read at once. Ask about less at a "
    "time, for example fewer items or a shorter time range."
)


class PromptTooLongError(HTTPException):
    """The input is longer than the model's input window. Its own status (413), apart
    from other bad requests, so a caller can send less instead of giving up. The
    provider's message is left out: it can quote the input."""

    def __init__(self, model: str, provider: ModelProvider) -> None:
        super().__init__(
            status_code=HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                f"The request is longer than the input window of model "
                f"'{model}' (provider '{provider}')."
            ),
        )


class LLMClient:
    def __init__(
        self,
        provider: ModelProvider,
        api_key: str | None = None,
        project_id: str | None = None,
        region: str | None = None,
        api_version: str | None = None,
        api_base: str | None = None,
        vertex_credentials: dict[str, str] | None = None,
        aws_bedrock_credentials: dict[str, str] | None = None,
    ):
        self.provider = provider
        self.api_key = api_key
        self.project_id = project_id
        self.region = region
        self.api_version = api_version
        self.api_base = api_base
        self.vertex_credentials = vertex_credentials
        self.aws_bedrock_credentials = aws_bedrock_credentials

    def record_token_usage(
        self,
        org_id: uuid.UUID,
        response: Optional[Union[ModelResponse, TextCompletionResponse]],
    ) -> None:
        """Bill `org_id` for the tokens consumed by an LLM response (UP-4390).

        For streaming async calls, the caller invokes this on the response
        built via litellm.stream_chunk_builder after the stream completes —
        acompletion doesn't know usage at return-time when streaming.
        Records via a fresh DB session so the write lands independently
        of the caller's transaction.
        """
        if response is None:
            return
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        total = getattr(usage, "total_tokens", None)
        if total is None:
            return
        record_org_token_usage(org_id, int(total))

    def _add_provider_credentials(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        if self.api_key:
            kwargs["api_key"] = self.api_key

        if self.provider == ModelProvider.AZURE:
            if not self.api_base:
                raise ValueError(
                    "api_base (Azure endpoint URL) is required for Azure provider",
                )
            if not self.api_version:
                raise ValueError("api_version is required for Azure provider")
            kwargs["api_base"] = self.api_base
            kwargs["api_version"] = self.api_version
        elif self.provider == ModelProvider.VERTEX_AI:
            if self.project_id:
                kwargs["vertex_project"] = self.project_id
            if self.region:
                kwargs["vertex_location"] = self.region
            if self.vertex_credentials is not None:
                kwargs["vertex_credentials"] = self.vertex_credentials
            else:
                logger.warning(
                    "Using default credentials. If there is no attached service account or cli authenticated user this will fail",
                )
        elif self.provider == ModelProvider.BEDROCK:
            if self.aws_bedrock_credentials is not None:
                if self.aws_bedrock_credentials.get("aws_access_key_id"):
                    kwargs["aws_access_key_id"] = self.aws_bedrock_credentials.get(
                        "aws_access_key_id",
                    )
                if self.aws_bedrock_credentials.get("aws_secret_access_key"):
                    kwargs["aws_secret_access_key"] = self.aws_bedrock_credentials.get(
                        "aws_secret_access_key",
                    )
                if self.aws_bedrock_credentials.get("aws_bedrock_runtime_endpoint"):
                    kwargs["aws_bedrock_runtime_endpoint"] = (
                        self.aws_bedrock_credentials.get("aws_bedrock_runtime_endpoint")
                    )
                if self.aws_bedrock_credentials.get("aws_role_name"):
                    kwargs["aws_role_name"] = self.aws_bedrock_credentials.get(
                        "aws_role_name",
                    )
                if self.aws_bedrock_credentials.get("aws_session_name"):
                    kwargs["aws_session_name"] = self.aws_bedrock_credentials.get(
                        "aws_session_name",
                    )

            if self.region:
                kwargs["aws_region_name"] = self.region

            if (
                "aws_access_key_id" in kwargs and "aws_secret_access_key" not in kwargs
            ) or (
                "aws_access_key_id" not in kwargs and "aws_secret_access_key" in kwargs
            ):
                raise ValueError(
                    "aws_access_key_id and aws_secret_access_key must be provided together",
                )
        elif self.provider == ModelProvider.VLLM:
            if self.api_base:
                kwargs["api_base"] = self.api_base
            else:
                raise ValueError("api_base is required for this provider")

        return kwargs

    def calculate_cost(
        self,
        response: Optional[Union[ModelResponse, TextCompletionResponse]],
    ) -> str:
        """Calculate the cost of an LLM response, returning '0.00' if cost data is unavailable."""
        if response is None:
            return "0.00"
        if self.provider == ModelProvider.VLLM:
            logger.warning("Cost calculation is not supported for the VLLM provider")
            return "0.00"
        try:
            cost_float = completion_cost(response)
            return f"{cost_float:.6f}"
        except Exception:
            model_name = getattr(response, "model", "unknown")
            logger.warning(f"Cost calculation not available for model={model_name}")
            return "0.00"

    async def acount_tokens(
        self,
        model: str,
        messages: List[dict[str, Any]],
    ) -> TokenCountResponse:
        # Route credentials through _add_provider_credentials so Azure
        # (api_version), Vertex (vertex_project/vertex_credentials), and
        # Bedrock (AWS creds) get the kwargs LiteLLM needs to resolve the
        # tokenizer. Without this, summarize_and_emit_replace raises on every
        # non-OpenAI provider and chatbot summarization silently breaks.
        kwargs = self._add_provider_credentials({})
        return await litellm.acount_tokens(
            model=model,
            messages=messages,
            **kwargs,
        )

    def _prompt_too_long(self, kwargs: dict[str, Any]) -> PromptTooLongError:
        # ContextWindowExceededError subclasses BadRequestError, so the except clause
        # that calls this must come before the BadRequestError one.
        error = PromptTooLongError(
            model=str(kwargs.get("model", "unknown")),
            provider=self.provider,
        )
        logger.warning(error.detail)
        return error

    def completion(
        self,
        *args: Any,
        org_id: uuid.UUID,
        **kwargs: Any,
    ) -> LLMModelResponse:
        # `org_id` is required (kw-only): every LLM call bills the org that
        # owns the resource being acted on (the task, dataset, annotation,
        # etc.). Unmetered orgs (default/system) are handled via
        # `tokens_limit IS NULL` — not by passing a sentinel here. UP-4390.
        enforce_token_quota(org_id)
        kwargs = self._add_provider_credentials(kwargs)

        try:
            response = litellm.completion(*args, **kwargs)
        except litellm.ContextWindowExceededError as e:
            raise self._prompt_too_long(kwargs) from e
        except litellm.BadRequestError as e:
            if "requires at least one non-system message" in str(e):
                raise HTTPException(
                    status_code=400,
                    detail=f"Provider '{self.provider}' requires at least one non-system message.",
                )
            raise HTTPException(
                status_code=400,
                detail=f"Bad request to provider '{self.provider}': {str(e)}",
            )
        except litellm.NotFoundError as e:
            # Model not found or not available
            error_msg = str(e)
            # Extract a cleaner error message
            if "was not found" in error_msg or "NOT_FOUND" in error_msg:
                model = kwargs.get("model", "unknown")
                raise HTTPException(
                    status_code=404,
                    detail=f"Model '{model}' is not available or not found for provider '{self.provider}'. Please check that the model exists and you have access to it.",
                )
            raise HTTPException(status_code=404, detail=f"Model not found: {error_msg}")
        except litellm.AuthenticationError as e:
            raise HTTPException(
                status_code=401,
                detail=f"Authentication failed for provider '{self.provider}': {str(e)}",
            )
        except litellm.RateLimitError as e:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded for provider '{self.provider}': {str(e)}",
            )
        except litellm.ServiceUnavailableError as e:
            # ServiceUnavailableError can wrap other errors
            error_msg = str(e)
            if "NotFoundError" in error_msg and (
                "was not found" in error_msg or "NOT_FOUND" in error_msg
            ):
                model = kwargs.get("model", "unknown")
                raise HTTPException(
                    status_code=404,
                    detail=f"Model '{model}' is not available or not found for provider '{self.provider}'. Please check that the model exists and you have access to it.",
                )
            raise HTTPException(
                status_code=503,
                detail=f"Service unavailable for provider '{self.provider}': {error_msg}",
            )
        except litellm.APIError as e:
            raise HTTPException(
                status_code=e.status_code if hasattr(e, "status_code") else 500,
                detail=f"API error from provider '{self.provider}': {str(e)}",
            )
        except Exception as e:
            logger.error(f"Unexpected error during completion: {e}", exc_info=True)
            raise HTTPException(
                status_code=500,
                detail=f"Unexpected error during completion: {str(e)}",
            )

        cost = self.calculate_cost(response)

        self.record_token_usage(org_id, response)

        llm_model_response = LLMModelResponse(
            response=response,
            cost=cost,
            structured_output_response=None,
        )

        message_content: Optional[str] = None
        if (
            response
            and response.choices
            and response.choices[0].message
            and response.choices[0].message.get("content") is not None
        ):
            message_content = response.choices[0].message.get("content")

        if (
            "response_format" in kwargs
            and isinstance(kwargs["response_format"], type)
            and issubclass(kwargs["response_format"], BaseModel)
            and message_content is not None
        ):
            response_format: type[BaseModel] = kwargs["response_format"]
            loaded_response = response_format.model_validate_json(message_content)
            llm_model_response.structured_output_response = loaded_response

        return llm_model_response

    async def acompletion(
        self,
        *args: Any,
        org_id: uuid.UUID,
        **kwargs: Any,
    ) -> ModelResponse | CustomStreamWrapper:
        # `org_id` is required (kw-only): every LLM call bills the org that
        # owns the resource being acted on. For non-streaming responses,
        # billing happens here. For streaming (CustomStreamWrapper), the
        # consumer must call `record_token_usage` after
        # `litellm.stream_chunk_builder` produces the final response —
        # token usage isn't known at return-time. UP-4390.
        enforce_token_quota(org_id)
        kwargs = self._add_provider_credentials(kwargs)

        try:
            response: ModelResponse | CustomStreamWrapper = await litellm.acompletion(
                *args,
                **kwargs,
            )
            if isinstance(response, ModelResponse):
                self.record_token_usage(org_id, response)
            return response
        except litellm.ContextWindowExceededError as e:
            raise self._prompt_too_long(kwargs) from e
        except litellm.BadRequestError as e:
            if "requires at least one non-system message" in str(e):
                raise HTTPException(
                    status_code=400,
                    detail=f"Provider '{self.provider}' requires at least one non-system message.",
                )
            raise HTTPException(
                status_code=400,
                detail=f"Bad request to provider '{self.provider}': {str(e)}",
            )
        except litellm.NotFoundError as e:
            # Model not found or not available
            error_msg = str(e)
            # Extract a cleaner error message
            if "was not found" in error_msg or "NOT_FOUND" in error_msg:
                model = kwargs.get("model", "unknown")
                raise HTTPException(
                    status_code=404,
                    detail=f"Model '{model}' is not available or not found for provider '{self.provider}'. Please check that the model exists and you have access to it.",
                )
            raise HTTPException(status_code=404, detail=f"Model not found: {error_msg}")
        except litellm.AuthenticationError as e:
            raise HTTPException(
                status_code=401,
                detail=f"Authentication failed for provider '{self.provider}': {str(e)}",
            )
        except litellm.RateLimitError as e:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded for provider '{self.provider}': {str(e)}",
            )
        except litellm.ServiceUnavailableError as e:
            # ServiceUnavailableError can wrap other errors
            error_msg = str(e)
            if "NotFoundError" in error_msg and (
                "was not found" in error_msg or "NOT_FOUND" in error_msg
            ):
                model = kwargs.get("model", "unknown")
                raise HTTPException(
                    status_code=404,
                    detail=f"Model '{model}' is not available or not found for provider '{self.provider}'. Please check that the model exists and you have access to it.",
                )
            raise HTTPException(
                status_code=503,
                detail=f"Service unavailable for provider '{self.provider}': {error_msg}",
            )
        except litellm.APIError as e:
            raise HTTPException(
                status_code=e.status_code if hasattr(e, "status_code") else 500,
                detail=f"API error from provider '{self.provider}': {str(e)}",
            )
        except Exception as e:
            logger.error(f"Unexpected error during completion: {e}", exc_info=True)
            raise HTTPException(
                status_code=500,
                detail=f"Unexpected error during completion: {str(e)}",
            )

    def get_available_models(self) -> List[str]:
        supported_text_models = get_supported_text_models()
        if self.provider in supported_text_models:
            return supported_text_models[self.provider]

        # Special handling for vLLM - LiteLLM has a bug where get_models always fails
        # because it checks if api_key is None, but get_api_key() always returns None for vLLM
        # So we call the vLLM /v1/models endpoint directly
        if self.provider == ModelProvider.VLLM:
            if not self.api_base:
                logger.error("api_base is required for vLLM provider")
                return []

            try:
                # Construct the models endpoint URL
                api_base = self.api_base.rstrip("/")
                models_url = f"{api_base}/models"

                # Prepare headers
                headers = {}
                if self.api_key:
                    headers["Authorization"] = f"Bearer {self.api_key}"

                # Make request to vLLM models endpoint
                response = httpx.get(models_url, headers=headers, timeout=10.0)
                response.raise_for_status()

                # Parse the response - vLLM follows OpenAI API format
                data = response.json()
                models = [model["id"] for model in data.get("data", [])]
                logger.info(f"Fetched {len(models)} models from vLLM endpoint")
                return models
            except Exception as e:
                logger.error(f"Failed to fetch models from vLLM endpoint: {e}")
                return []

        # if provider isn't in the pre-configured set of liteLLM cost
        # fallback to fetching from provider's API
        # this may return models the provider supports that are not text models
        # currently, there is no way to filter
        return litellm.get_valid_models(
            api_key=self.api_key,
            check_provider_endpoint=True,
            custom_llm_provider=self.provider,
        )
