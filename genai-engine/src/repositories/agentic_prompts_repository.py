import copy
import logging
import uuid
from typing import List, Type, cast

import litellm
from arthur_common.models.llm_model_providers import (
    LLMConfigSettings,
    LLMResponseFormat,
    LLMResponseFormatEnum,
)
from fastapi import HTTPException
from litellm import supports_response_schema
from pydantic import BaseModel
from sqlalchemy.orm import Session
from starlette.responses import StreamingResponse
from starlette.status import HTTP_400_BAD_REQUEST

from clients.llm.llm_client import LLMClient
from db_models.agentic_prompt_models import (
    DatabaseAgenticPrompt,
    DatabaseAgenticPromptVersionTag,
)
from repositories.base_llm_repository import BaseLLMRepository
from repositories.model_provider_repository import ModelProviderRepository
from schemas.agentic_prompt_schemas import AgenticPrompt
from schemas.request_schemas import (
    CompletionRequest,
    CreateAgenticPromptRequest,
    PromptCompletionRequest,
    VariableRenderingRequest,
)
from schemas.response_schemas import (
    AgenticPromptRunResponse,
    AgenticPromptVersionListResponse,
    AgenticPromptVersionResponse,
)
from services.prompt.chat_completion_service import (
    ChatCompletionService,
    CompletionParamsHook,
)
from services.prompt.prompt_caching import (
    apply_shared_prefix_caching,
    system_prompt_cache_key,
)
from utils.constants import ARTHUR_SYSTEM_TASK_ID, EMPTY_MODEL_PROVIDER

logger = logging.getLogger(__name__)


class AgenticPromptRepository(
    BaseLLMRepository[
        DatabaseAgenticPrompt,  # type: ignore[type-var]
        DatabaseAgenticPromptVersionTag,
        CreateAgenticPromptRequest,
    ],
):
    db_model: Type[DatabaseAgenticPrompt] = DatabaseAgenticPrompt
    tag_db_model: Type[DatabaseAgenticPromptVersionTag] = (
        DatabaseAgenticPromptVersionTag
    )
    version_list_response_model: Type[BaseModel] = AgenticPromptVersionListResponse

    def __init__(self, db_session: Session):
        super().__init__(db_session)
        self.model_provider_repo = ModelProviderRepository(db_session)

    def from_db_model(self, db_prompt: DatabaseAgenticPrompt) -> AgenticPrompt:
        # Added the type override to avoid type error when overriding the method from the base class
        tags = self._get_all_tags_for_item_version(db_prompt)

        return AgenticPrompt(
            name=db_prompt.name,
            messages=db_prompt.messages,
            model_name=db_prompt.model_name,
            model_provider=db_prompt.model_provider,
            version=db_prompt.version,
            tools=db_prompt.tools,
            variables=db_prompt.variables,
            tags=tags or [],
            config=db_prompt.config,
            created_at=db_prompt.created_at,
            deleted_at=db_prompt.deleted_at,
        )

    def _extract_variables_from_item(
        self,
        item: CreateAgenticPromptRequest,
    ) -> List[str]:
        return list(
            self.chat_completion_service.find_missing_variables_in_messages(
                variable_map={},
                messages=item.messages,
            ),
        )

    def _to_versions_reponse_item(
        self,
        db_item: DatabaseAgenticPrompt,
    ) -> AgenticPromptVersionResponse:
        num_messages = len(db_item.messages or [])
        num_tools = len(db_item.tools or [])
        tags = self._get_all_tags_for_item_version(db_item)

        return AgenticPromptVersionResponse(
            version=db_item.version,
            created_at=db_item.created_at,
            deleted_at=db_item.deleted_at,
            model_provider=db_item.model_provider,
            model_name=db_item.model_name,
            num_messages=num_messages,
            num_tools=num_tools,
            tags=tags or [],
        )

    def _clear_db_item_data(self, db_item: DatabaseAgenticPrompt) -> None:
        db_item.model_name = ""
        db_item.messages = []
        db_item.tools = None
        db_item.config = None

    def save_llm_item(
        self,
        task_id: str,
        item_name: str,
        item: CreateAgenticPromptRequest,
        commit: bool = True,
    ) -> AgenticPrompt:
        if item.model_name == "":
            raise ValueError("Model name cannot be empty.")
        return cast(
            AgenticPrompt,
            super().save_llm_item(task_id, item_name, item, commit=commit),
        )

    async def run_unsaved_prompt(
        self,
        unsaved_prompt: CompletionRequest,
        org_id: uuid.UUID,
    ) -> AgenticPromptRunResponse | StreamingResponse:
        llm_client = self.model_provider_repo.get_model_provider_client(
            provider=unsaved_prompt.model_provider,
        )
        prompt, completion_request = ChatCompletionService.to_prompt_and_request(
            unsaved_prompt,
        )
        return await self.chat_completion_service.execute_prompt_completion(
            llm_client,
            prompt,
            completion_request,
            org_id=org_id,
        )

    def runnable_prompt(
        self,
        task_id: str,
        prompt_name: str,
        prompt_version: str,
    ) -> tuple[AgenticPrompt, LLMClient, CompletionParamsHook | None]:
        """A saved prompt of any task as it runs: on the default model if it was saved
        with 'empty', the client of its provider, and its prompt caching."""
        prompt = self._with_resolved_model(
            self.get_llm_item(
                task_id,
                prompt_name,
                prompt_version,
            ),
        )
        llm_client = self.model_provider_repo.get_model_provider_client(
            provider=prompt.require_configured_provider(),
        )
        return prompt, llm_client, self._system_prompt_caching(task_id, prompt)

    async def run_saved_prompt(
        self,
        task_id: str,
        prompt_name: str,
        prompt_version: str,
        completion_request: PromptCompletionRequest,
        org_id: uuid.UUID,
    ) -> AgenticPromptRunResponse | StreamingResponse:
        """Run a saved prompt of any task, on the default model if it was saved with
        'empty'."""
        prompt, llm_client, prepare_params = self.runnable_prompt(
            task_id,
            prompt_name,
            prompt_version,
        )
        return await self.chat_completion_service.execute_prompt_completion(
            llm_client,
            prompt,
            completion_request,
            org_id=org_id,
            prepare_params=prepare_params,
        )

    @staticmethod
    def _system_prompt_caching(
        task_id: str,
        prompt: AgenticPrompt,
    ) -> CompletionParamsHook | None:
        """Prompt caching for the prompts Arthur runs in its own system task, which
        run in batches on the same variables. Customer prompts are sent as saved."""
        if task_id != ARTHUR_SYSTEM_TASK_ID:
            return None
        provider = prompt.require_configured_provider()
        # captured now: rendering replaces the variables in the prompt's messages
        templates = [
            message.content if isinstance(message.content, str) else None
            for message in prompt.messages
        ]
        return lambda completion_params: apply_shared_prefix_caching(
            completion_params,
            provider=provider,
            model_name=prompt.model_name,
            templates=templates,
            cache_key=system_prompt_cache_key(prompt.name),
        )

    @staticmethod
    def _known_not_to_support_schema(provider: str, model_name: str) -> bool:
        """Whether litellm knows the model and says it cannot answer in a JSON schema.

        A model litellm has no entry for (a self-hosted deployment, a new release) is not
        refused: litellm reports no support for it only because it knows nothing about
        it, and the provider is left to answer."""
        try:
            litellm.get_model_info(model=model_name, custom_llm_provider=provider)
        except Exception:
            return False
        return not supports_response_schema(
            model=model_name,
            custom_llm_provider=provider,
        )

    def _with_resolved_model(self, prompt: AgenticPrompt) -> AgenticPrompt:
        """The prompt with the model it runs on. A prompt saved with the 'empty'
        placeholder runs on the instance's default model provider, with that provider's
        reasoning defaults where the model takes them, as an eval would; one that names
        its model keeps it, and its own settings."""
        if prompt.model_provider != EMPTY_MODEL_PROVIDER:
            return prompt
        provider, model_name = self.model_provider_repo.resolve_model(None, None)
        response_format = prompt.config.response_format if prompt.config else None
        # The prompt's author could not see which model would answer, so a schema
        # it asks for is checked here rather than left to fail inside the provider.
        if (
            isinstance(response_format, LLMResponseFormat)
            and response_format.type == LLMResponseFormatEnum.JSON_SCHEMA
            and self._known_not_to_support_schema(provider.value, model_name)
        ):
            raise HTTPException(
                status_code=HTTP_400_BAD_REQUEST,
                detail=(
                    f"Prompt '{prompt.name}' needs structured output, which the "
                    f"default model {model_name} ({provider.value}) does not support. "
                    "Choose a default model that does on the Model Providers page."
                ),
            )
        # The prompt's author could not pick reasoning settings for an unknown model, so
        # the provider's defaults fill them, only for a model that accepts them.
        config = prompt.config.model_dump(exclude_none=True) if prompt.config else {}
        self.model_provider_repo.apply_eval_defaults(provider, model_name, config)
        return prompt.model_copy(
            update={
                "model_provider": provider.value,
                "model_name": model_name,
                "config": LLMConfigSettings(**config) if config else None,
            },
        )

    def render_saved_prompt(
        self,
        task_id: str,
        prompt_name: str,
        prompt_version: str,
        render_request: VariableRenderingRequest,
    ) -> AgenticPrompt:
        """
        Render a saved prompt by replacing template variables with provided values.

        Args:
            task_id: The task ID
            prompt_name: The name of the prompt
            prompt_version: The version identifier ('latest', version number, or ISO datetime)
            render_request: VariableRenderingRequest containing variables for template substitution

        Returns:
            AgenticPrompt with rendered messages

        Raises:
            ValueError: If prompt not found or required variables are missing
            jinja2.exceptions.TemplateSyntaxError: If template syntax is invalid
            jinja2.exceptions.UndefinedError: If required variables are not provided
        """
        # Get the prompt from the database
        prompt = self.get_llm_item(
            task_id,
            prompt_name,
            prompt_version,
        )

        # Build variable map from the request
        variable_map = render_request._variable_map if render_request.variables else {}

        # Check for missing variables if strict mode is enabled
        if render_request.strict:
            missing_vars = (
                self.chat_completion_service.find_missing_variables_in_messages(
                    variable_map,
                    prompt.messages,
                )
            )
            if missing_vars:
                raise ValueError(
                    f"Missing values for the following variables: {', '.join(sorted(missing_vars))}",
                )

        # Create a copy of messages and render them
        rendered_messages = copy.deepcopy(prompt.messages)
        rendered_messages = self.chat_completion_service.replace_variables(
            variable_map,
            rendered_messages,
        )

        # Return a new AgenticPrompt with rendered messages
        return AgenticPrompt(
            name=prompt.name,
            messages=rendered_messages,
            model_name=prompt.model_name,
            model_provider=prompt.model_provider,
            version=prompt.version,
            tools=prompt.tools,
            variables=prompt.variables,
            tags=prompt.tags,
            config=prompt.config,
            created_at=prompt.created_at,
            deleted_at=prompt.deleted_at,
        )

    def get_llm_item(
        self,
        task_id: str,
        item_name: str,
        item_version: str = "latest",
    ) -> AgenticPrompt:
        return cast(
            AgenticPrompt,
            super().get_llm_item(task_id, item_name, item_version),
        )
