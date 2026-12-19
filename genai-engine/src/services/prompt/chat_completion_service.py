import logging
import uuid
import warnings
from datetime import datetime, timezone
from typing import (
    Any,
    AsyncGenerator,
    Callable,
    Dict,
    List,
    Set,
    Tuple,
    Union,
    cast,
)

from arthur_common.models.llm_model_providers import (
    LLMResponseFormat,
    OpenAIMessage,
    OpenAIMessageType,
    ToolChoiceEnum,
)
from fastapi.responses import StreamingResponse
from jinja2 import meta
from jinja2.sandbox import SandboxedEnvironment
from litellm import (
    ContextWindowExceededError,
    CustomStreamWrapper,
    Message,
    stream_chunk_builder,
)
from litellm.types.utils import (
    ChatCompletionMessageCustomToolCall,
    ChatCompletionMessageToolCall,
    ModelResponse,
    ModelResponseStream,
)

from clients.llm.llm_client import (
    PROMPT_TOO_LONG_DETAIL,
    LLMClient,
    LLMModelResponse,
    PromptTooLongError,
)
from schemas.agentic_prompt_schemas import AgenticPrompt
from schemas.enums import SSEEventType
from schemas.request_schemas import CompletionRequest, PromptCompletionRequest
from schemas.response_schemas import AgenticPromptRunResponse
from utils.sse_events import format_sse, format_sse_error

# litellm's Anthropic streaming handler sets Choices instead of StreamingChoices on chunks,
# causing pydantic serialization warnings on model_dump_json() and completion_cost().
# This is a litellm bug — suppress it process-wide to avoid noise in logs.
warnings.filterwarnings(
    "ignore",
    message="Pydantic serializer warnings",
    category=UserWarning,
)

logger = logging.getLogger(__name__)

# Edits the rendered completion params in place before the request is sent
CompletionParamsHook = Callable[[Dict[str, Any]], None]


class ChatCompletionService:
    """Service for running a chat completion"""

    def __init__(self) -> None:
        # autoescape=False because Jinja automatically HTML-escapes items by default. Ex:
        #   if text = "{{ name }}" and variables = {"name": "<Bob>"}
        #   autoescape=False "{{ name }}" -> "<Bob>"
        #   autoescape=True "{{ name }}" -> "&lt;Bob&gt;"
        self._jinja_env = SandboxedEnvironment(autoescape=False)

    # ============================================================================
    # Variable Validation and Replacement
    # ============================================================================

    def find_undeclared_variables_in_text(
        self,
        text: str,
    ) -> Set[str]:
        template_ast = self._jinja_env.parse(text)
        return meta.find_undeclared_variables(template_ast)

    def _find_missing_variables_in_variable_map(
        self,
        variable_map: Dict[str, str],
        text: str,
    ) -> List[str]:
        undeclared_vars = self.find_undeclared_variables_in_text(text)
        return [v for v in undeclared_vars if v not in variable_map]

    def find_missing_variables_in_messages(
        self,
        variable_map: Dict[str, str],
        messages: List[OpenAIMessage],
    ) -> Set[str]:
        missing_vars = set()
        for message in messages:
            if message.content is not None:
                if isinstance(message.content, str):
                    missing_vars.update(
                        self._find_missing_variables_in_variable_map(
                            variable_map,
                            message.content,
                        ),
                    )
                elif isinstance(message.content, list):
                    for item in message.content:
                        if item.type == OpenAIMessageType.TEXT.value and item.text:
                            missing_vars.update(
                                self._find_missing_variables_in_variable_map(
                                    variable_map,
                                    item.text,
                                ),
                            )

            for tool_call in message.tool_calls or []:
                missing_vars.update(
                    self._find_missing_variables_in_variable_map(
                        variable_map,
                        tool_call.function.arguments,
                    ),
                )

        return missing_vars

    def _replace_variables_in_text(
        self,
        variable_map: Dict[str, str],
        text: str,
    ) -> str:
        template = self._jinja_env.from_string(text)
        return template.render(**variable_map)

    def replace_variables(
        self,
        variable_map: Dict[str, str],
        messages: List[OpenAIMessage],
    ) -> list[OpenAIMessage]:
        for message in messages:
            if message.content is not None:
                if isinstance(message.content, str):
                    message.content = self._replace_variables_in_text(
                        variable_map,
                        message.content,
                    )
                elif isinstance(message.content, list):
                    for item in message.content:
                        if item.type == OpenAIMessageType.TEXT.value and item.text:
                            item.text = self._replace_variables_in_text(
                                variable_map,
                                item.text,
                            )

            for tool_call in message.tool_calls or []:
                tool_call.function.arguments = self._replace_variables_in_text(
                    variable_map,
                    tool_call.function.arguments,
                )

        return messages

    @staticmethod
    def to_prompt_and_request(
        unsaved_prompt: CompletionRequest,
    ) -> Tuple[AgenticPrompt, PromptCompletionRequest]:
        """
        Convert an unsaved run request into its corresponding AgenticPrompt and PromptCompletionRequest
        """
        prompt = AgenticPrompt(
            name="test_unsaved_prompt",
            created_at=datetime.now(timezone.utc),
            **unsaved_prompt.model_dump(exclude={"completion_request"}),
        )
        return prompt, unsaved_prompt.completion_request

    # ============================================================================
    # Completion Helpers and Methods
    # ============================================================================

    @staticmethod
    def _function_tool_calls(
        tool_calls: (
            list[ChatCompletionMessageToolCall | ChatCompletionMessageCustomToolCall]
            | None
        ),
    ) -> list[ChatCompletionMessageToolCall] | None:
        """
        Keep only function tool calls.

        litellm widened Message.tool_calls to also carry OpenAI custom tool calls, which
        AgenticPromptRunResponse does not model. Drop them rather than widening the response.

        Args:
            tool_calls: Tool calls off a completion message, may be None

        Returns:
            The function tool calls, or None if the message had none
        """
        if tool_calls is None:
            return None

        return [
            tool_call
            for tool_call in tool_calls
            if isinstance(tool_call, ChatCompletionMessageToolCall)
        ]

    @staticmethod
    def _extract_token_counts(
        response: Any,
    ) -> tuple[None | int, None | int, None | int]:
        """
        Extract token counts from a response object's usage attribute.

        Args:
            response: Response object (ModelResponse, TextCompletionResponse, etc.) that may have a usage attribute

        Returns:
            Tuple of (input_tokens, output_tokens, total_tokens), all may be None
        """
        input_tokens = None
        output_tokens = None
        total_tokens = None

        if hasattr(response, "usage") and response.usage:
            usage = response.usage
            input_tokens = getattr(usage, "prompt_tokens", None)
            output_tokens = getattr(usage, "completion_tokens", None)
            total_tokens = getattr(usage, "total_tokens", None)

        return input_tokens, output_tokens, total_tokens

    @staticmethod
    def _extract_cache_token_counts(response: Any) -> tuple[None | int, None | int]:
        """The prompt tokens a provider read from its prompt cache and wrote to it,
        when the response's usage says so. Providers name these differently: a
        `prompt_tokens_details.cached_tokens` count, or Anthropic's
        `cache_read_input_tokens` and `cache_creation_input_tokens`."""
        usage = getattr(response, "usage", None)
        if not usage:
            return None, None
        details = getattr(usage, "prompt_tokens_details", None)
        read = getattr(usage, "cache_read_input_tokens", None)
        if read is None:
            read = getattr(details, "cached_tokens", None)
        written = getattr(usage, "cache_creation_input_tokens", None)
        if written is None:
            written = getattr(details, "cache_creation_tokens", None)
        return (
            read if isinstance(read, int) else None,
            written if isinstance(written, int) else None,
        )

    def _get_completion_params(
        self,
        prompt: AgenticPrompt,
        completion_request: PromptCompletionRequest = PromptCompletionRequest(),
    ) -> Tuple[str, Dict[str, Any]]:
        model = (
            prompt.model_name
            if prompt.model_name.startswith(prompt.model_provider + "/")
            else prompt.model_provider + "/" + prompt.model_name
        )

        completion_params: dict[str, Any] = {
            "messages": [
                message.model_dump(exclude_none=True) for message in prompt.messages
            ],
        }

        if prompt.tools:
            completion_params["tools"] = [
                tool.model_dump(exclude_none=True) for tool in prompt.tools
            ]

        # flatten config params to pass into litellm properly
        if prompt.config:
            if prompt.config.timeout:
                completion_params["timeout"] = prompt.config.timeout
            if prompt.config.temperature:
                completion_params["temperature"] = prompt.config.temperature
            if prompt.config.top_p:
                completion_params["top_p"] = prompt.config.top_p
            if prompt.config.max_tokens:
                completion_params["max_tokens"] = prompt.config.max_tokens
            if prompt.config.stop:
                completion_params["stop"] = prompt.config.stop
            if prompt.config.presence_penalty:
                completion_params["presence_penalty"] = prompt.config.presence_penalty
            if prompt.config.frequency_penalty:
                completion_params["frequency_penalty"] = prompt.config.frequency_penalty
            if prompt.config.seed:
                completion_params["seed"] = prompt.config.seed
            if prompt.config.logprobs:
                completion_params["logprobs"] = prompt.config.logprobs
            if prompt.config.top_logprobs:
                completion_params["top_logprobs"] = prompt.config.top_logprobs
            if prompt.config.logit_bias:
                completion_params["logit_bias"] = [
                    logit_bias.model_dump(exclude_none=True)
                    for logit_bias in prompt.config.logit_bias
                ]
            if prompt.config.max_completion_tokens:
                completion_params["max_completion_tokens"] = (
                    prompt.config.max_completion_tokens
                )
            if prompt.config.reasoning_effort:
                completion_params["reasoning_effort"] = (
                    prompt.config.reasoning_effort.value
                )
            if prompt.config.thinking:
                completion_params["thinking"] = dict(prompt.config.thinking)
            if prompt.config.tool_choice:
                if isinstance(prompt.config.tool_choice, ToolChoiceEnum):
                    completion_params["tool_choice"] = prompt.config.tool_choice.value
                else:
                    completion_params["tool_choice"] = (
                        prompt.config.tool_choice.model_dump(exclude_none=True)
                    )
            if prompt.config.response_format:
                # either get the json_object/schema response format or pass in the pydantic model
                response_format = prompt.config.response_format
                if isinstance(response_format, LLMResponseFormat):
                    completion_params["response_format"] = response_format.model_dump(
                        exclude_none=True,
                    )
                else:
                    completion_params["response_format"] = response_format
            if prompt.config.stream_options:
                completion_params["stream_options"] = (
                    prompt.config.stream_options.model_dump(exclude_none=True)
                )

        # validate all variables are passed in to the prompt if strict mode is enabled
        if completion_request.strict == True:
            missing_vars = self.find_missing_variables_in_messages(
                completion_request._variable_map,
                prompt.messages,
            )
            if missing_vars:
                raise ValueError(
                    f"Missing values for the following variables: {', '.join(sorted(missing_vars))}",
                )

        # replace variables in messages
        completion_messages = prompt.messages
        if completion_request.variables:
            completion_messages = self.replace_variables(
                completion_request._variable_map,
                completion_messages,
            )

        completion_params["messages"] = [
            message.model_dump(exclude_none=True) for message in completion_messages
        ]

        if completion_request.stream is not None:
            completion_params["stream"] = completion_request.stream

        # not allowed to have tool_choice if no tools are provided
        if prompt.tools is None:
            completion_params.pop("tool_choice", None)

        return model, completion_params

    def run_chat_completion_raw_response(
        self,
        prompt: AgenticPrompt,
        llm_client: LLMClient,
        completion_request: PromptCompletionRequest = PromptCompletionRequest(),
        *,
        org_id: uuid.UUID,
        prepare_params: CompletionParamsHook | None = None,
    ) -> LLMModelResponse:
        model, completion_params = self._get_completion_params(
            prompt,
            completion_request,
        )
        if prepare_params is not None:
            prepare_params(completion_params)
        return llm_client.completion(model=model, org_id=org_id, **completion_params)

    def run_chat_completion(
        self,
        prompt: AgenticPrompt,
        llm_client: LLMClient,
        completion_request: PromptCompletionRequest = PromptCompletionRequest(),
        *,
        org_id: uuid.UUID,
        prepare_params: CompletionParamsHook | None = None,
    ) -> AgenticPromptRunResponse:
        if prompt.has_been_deleted():
            raise ValueError(
                f"Cannot run chat completion for this prompt because it was deleted on: {prompt.deleted_at}",
            )

        llm_model_response = self.run_chat_completion_raw_response(
            prompt,
            llm_client,
            completion_request,
            org_id=org_id,
            prepare_params=prepare_params,
        )
        if not isinstance(llm_model_response.response, ModelResponse):
            raise ValueError("Response is not a ModelResponse")
        if hasattr(llm_model_response.response.choices[0], "message"):
            msg: Message = cast(
                Message,
                getattr(llm_model_response.response.choices[0], "message"),
            )
            # Extract token counts from usage if available
            input_tokens, output_tokens, total_tokens = self._extract_token_counts(
                llm_model_response.response,
            )
            cache_read_tokens, cache_write_tokens = self._extract_cache_token_counts(
                llm_model_response.response,
            )

            return AgenticPromptRunResponse(
                content=msg.content,
                tool_calls=self._function_tool_calls(msg.tool_calls),
                cost=llm_model_response.cost or "",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
            )
        else:
            raise ValueError("No message from model")

    async def stream_chat_completion(
        self,
        prompt: AgenticPrompt,
        llm_client: LLMClient,
        completion_request: PromptCompletionRequest = PromptCompletionRequest(),
        *,
        org_id: uuid.UUID,
        prepare_params: CompletionParamsHook | None = None,
    ) -> AsyncGenerator[str, None]:
        try:
            if prompt.has_been_deleted():
                raise ValueError(
                    f"Cannot stream chat completion for this prompt because it was deleted on: {prompt.deleted_at}",
                )

            model, completion_params = self._get_completion_params(
                prompt,
                completion_request,
            )
            if prepare_params is not None:
                prepare_params(completion_params)
            response = await llm_client.acompletion(
                model=model,
                org_id=org_id,
                **completion_params,
            )

            collected_chunks: list[
                ModelResponse | ModelResponseStream | CustomStreamWrapper
            ] = []
            if isinstance(response, CustomStreamWrapper):
                async for chunk in response:
                    collected_chunks.append(chunk)
                    yield f"event: chunk\ndata: {chunk.model_dump_json()}\n\n"
            elif isinstance(response, ModelResponse):
                collected_chunks.append(response)
            else:
                raise NotImplementedError(
                    f"Unsupported response type: {type(response)}",
                )

            complete_response = stream_chunk_builder(
                collected_chunks,
                messages=completion_params.get("messages", []),
            )

            # Streaming billing closure: acompletion can't record at
            # return-time because usage isn't known until the stream is
            # consumed. Record now, before yielding the final response.
            llm_client.record_token_usage(org_id, complete_response)

            cost = llm_client.calculate_cost(complete_response)

            if not complete_response:
                yield format_sse_error("No response from model", wrap=False)
            elif not complete_response.choices:
                yield format_sse_error("No choices from model", wrap=False)
            elif hasattr(complete_response.choices[0], "message"):
                msg: Message = cast(
                    Message,
                    getattr(complete_response.choices[0], "message"),
                )
                # Extract token counts from usage if available
                input_tokens, output_tokens, total_tokens = self._extract_token_counts(
                    complete_response,
                )
                cache_read_tokens, cache_write_tokens = (
                    self._extract_cache_token_counts(complete_response)
                )

                data = AgenticPromptRunResponse(
                    content=msg.content,
                    tool_calls=self._function_tool_calls(msg.tool_calls),
                    cost=cost,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    total_tokens=total_tokens,
                    cache_read_tokens=cache_read_tokens,
                    cache_write_tokens=cache_write_tokens,
                ).model_dump_json()

                yield format_sse(SSEEventType.FINAL_RESPONSE, data)
        except PromptTooLongError:
            # str(e) would prefix the status code ("413: ...")
            yield format_sse_error(PROMPT_TOO_LONG_DETAIL, wrap=False)
        except ContextWindowExceededError:
            # litellm can defer the provider request until the stream is first read,
            # past LLMClient.acompletion's mapping. The error's text can quote the
            # input, so it is not logged.
            logger.warning(
                "Prompt too long for model %s while streaming",
                prompt.model_name,
            )
            yield format_sse_error(PROMPT_TOO_LONG_DETAIL, wrap=False)
        except Exception as e:
            yield format_sse_error(str(e), wrap=False)

    async def execute_prompt_completion(
        self,
        llm_client: LLMClient,
        prompt: AgenticPrompt,
        completion_request: PromptCompletionRequest,
        *,
        org_id: uuid.UUID,
        prepare_params: CompletionParamsHook | None = None,
    ) -> Union[AgenticPromptRunResponse, StreamingResponse]:
        """Helper to execute prompt completion with or without streaming"""
        if completion_request.stream is None or completion_request.stream == False:
            return self.run_chat_completion(
                prompt,
                llm_client,
                completion_request,
                org_id=org_id,
                prepare_params=prepare_params,
            )

        return StreamingResponse(
            self.stream_chat_completion(
                prompt,
                llm_client,
                completion_request,
                org_id=org_id,
                prepare_params=prepare_params,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )
