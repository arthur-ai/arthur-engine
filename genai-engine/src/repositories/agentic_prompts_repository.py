import copy
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import List, Optional, Type, cast

import litellm
from arthur_common.models.common_schemas import VariableTemplateValue
from arthur_common.models.llm_model_providers import (
    LLMConfigSettings,
    LLMResponseFormat,
    LLMResponseFormatEnum,
    OpenAIMessage,
    ToolCall,
    ToolCallFunction,
)
from fastapi import HTTPException
from litellm import supports_response_schema
from openinference.semconv.trace import SpanAttributes
from opentelemetry.proto.trace.v1.trace_pb2 import Status
from pydantic import BaseModel
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse
from starlette.status import HTTP_400_BAD_REQUEST

from clients.llm.llm_client import LLMClient
from db_models.agentic_prompt_models import (
    DatabaseAgenticPrompt,
    DatabaseAgenticPromptVersionTag,
)
from db_models.telemetry_models import DatabaseSpan, DatabaseTraceMetadata
from repositories.base_llm_repository import BaseLLMRepository
from repositories.model_provider_repository import ModelProviderRepository
from schemas.agentic_prompt_schemas import AgenticPrompt
from schemas.request_schemas import (
    CompletionRequest,
    CreateAgenticPromptRequest,
    PromptCompletionRequest,
    SystemTaskSessionSummary,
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
from services.trace.derived_ids import derive_span_id, derive_trace_id
from services.trace.internal_trace_service import (
    InternalTraceService,
    TraceSpanBuilder,
)
from utils.constants import ARTHUR_SYSTEM_TASK_ID, EMPTY_MODEL_PROVIDER
from utils.trace import timestamp_ns_to_datetime

logger = logging.getLogger(__name__)


def trace_id_from_session_id(session_id: str) -> bytes:
    # Runs with the same session id share a trace.
    return derive_trace_id(session_id)


def recorded_input_messages(
    renderer: ChatCompletionService,
    messages: List[OpenAIMessage],
    variables: Optional[List[VariableTemplateValue]],
) -> List[OpenAIMessage]:
    """The prompt's messages as a span records them: rendered by the renderer the run
    itself uses, on a copy, so the span shows what the provider is sent, each variable
    in full. A template that does not render is recorded as it is written: recording
    never fails the run."""
    if not variables:
        return copy.deepcopy(messages)
    try:
        return renderer.replace_variables(
            {v.name: v.value for v in variables},
            copy.deepcopy(messages),
        )
    except Exception:
        logger.exception("Failed to render the prompt's messages for its span")
        return copy.deepcopy(messages)


def session_step_span_id(session_id: str, index: int, name: str) -> bytes:
    """The span of one step a session's caller reports in its summary."""
    return derive_span_id(session_id, f"step:{index}:{name}")


def _utc(ns: int) -> datetime:
    return datetime.fromtimestamp(ns / 1e9, tz=timezone.utc)


def session_root_span_id(session_id: str) -> bytes:
    """The span a session's system-task prompt runs are recorded under, as the
    chatbot's calls are under its agent span."""
    return derive_span_id(session_id, "root")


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

    async def run_saved_prompt(
        self,
        task_id: str,
        prompt_name: str,
        prompt_version: str,
        completion_request: PromptCompletionRequest,
        org_id: uuid.UUID,
        session_id: Optional[str] = None,
    ) -> AgenticPromptRunResponse | StreamingResponse:
        """Run a saved prompt of any task, on the default model if it was saved with
        'empty'. A non-streamed run in the Arthur system task is also recorded as an
        LLM span; runs with the same `session_id` share one trace."""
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
        prepare_params = self._system_prompt_caching(task_id, prompt)
        if task_id == ARTHUR_SYSTEM_TASK_ID and not completion_request.stream:
            # The model call blocks, so it runs in a worker thread: on the event loop it
            # would hold every other request, and a caller's parallel calls would run
            # one after another.
            return await run_in_threadpool(
                self._run_recorded,
                prompt,
                llm_client,
                completion_request,
                org_id,
                session_id,
                prepare_params,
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

    def _run_recorded(
        self,
        prompt: AgenticPrompt,
        llm_client: LLMClient,
        completion_request: PromptCompletionRequest,
        org_id: uuid.UUID,
        session_id: Optional[str],
        prepare_params: CompletionParamsHook | None,
    ) -> AgenticPromptRunResponse:
        """Run the prompt and record the call as an LLM span in the system task.

        The span holds the prompt's name and version, the model, the messages sent, the
        reply, the tokens, the cost, the latency (its start and end) and, for a failed
        call, the error's type. Every variable is recorded in full
        (`recorded_input_messages`). Recording never fails the run.
        """
        tracer = InternalTraceService(
            self.db_session,
            task_id=ARTHUR_SYSTEM_TASK_ID,
            service_name="system task prompt",
            trace_id=trace_id_from_session_id(session_id) if session_id else None,
        )
        root_span_id: Optional[bytes] = None
        if session_id:
            try:
                root_span_id = self._open_session_root(tracer, session_id)
            except Exception:
                # Recording never fails the run: the run is recorded without its root.
                logger.exception("Failed to open the session's root span")
                self.db_session.rollback()
        span = tracer.start_llm_span(
            None,
            model_name=prompt.model_name,
            model_provider=str(prompt.model_provider),
        )
        if root_span_id is not None:
            span.parent_span_id = root_span_id
        span.name = prompt.name
        span.set_attribute(SpanAttributes.LLM_PROMPT_TEMPLATE_VERSION, prompt.version)
        span.set_attribute(
            SpanAttributes.METADATA,
            json.dumps({"prompt_name": prompt.name, "prompt_version": prompt.version}),
        )
        if session_id:
            span.set_attribute(SpanAttributes.SESSION_ID, session_id)
        tracer.set_llm_input_messages(
            span,
            recorded_input_messages(
                self.chat_completion_service,
                prompt.messages,
                completion_request.variables,
            ),
        )
        try:
            response = self.chat_completion_service.run_chat_completion(
                prompt,
                llm_client,
                completion_request,
                org_id=org_id,
                prepare_params=prepare_params,
            )
        except Exception as e:
            status = f" {e.status_code}" if isinstance(e, HTTPException) else ""
            tracer.end_span_with_error(span, f"{type(e).__name__}{status}")
            tracer.flush()
            self._extend_session_root(tracer, root_span_id, span)
            raise
        for attribute, tokens in (
            (SpanAttributes.LLM_TOKEN_COUNT_PROMPT, response.input_tokens),
            (SpanAttributes.LLM_TOKEN_COUNT_COMPLETION, response.output_tokens),
            (SpanAttributes.LLM_TOKEN_COUNT_TOTAL, response.total_tokens),
        ):
            if tokens is not None:
                span.set_attribute(attribute, tokens)
        content = response.content or ""
        tracer.set_llm_response(
            span,
            content=content,
            tool_calls=[
                ToolCall(
                    id=call.id,
                    type="function",
                    function=ToolCallFunction(
                        name=call.function.name or "",
                        arguments=call.function.arguments or "{}",
                    ),
                )
                for call in response.tool_calls or []
            ],
            output_envelope="raw" if content.lstrip().startswith("{") else "text",
        )
        try:
            span.set_attribute(SpanAttributes.LLM_COST_TOTAL, float(response.cost))
        except (TypeError, ValueError):
            pass
        tracer.end_span(span)
        tracer.flush()
        self._extend_session_root(tracer, root_span_id, span)
        return response

    def _session_root(
        self,
        tracer: InternalTraceService,
        root_span_id: bytes,
        lock: bool = False,
    ) -> Optional[DatabaseSpan]:
        query = self.db_session.query(DatabaseSpan).filter(
            DatabaseSpan.task_id == ARTHUR_SYSTEM_TASK_ID,
            DatabaseSpan.trace_id == tracer.trace_id.hex(),
            DatabaseSpan.span_id == root_span_id.hex(),
        )
        if lock:
            # A session's runs can end in parallel requests. The lock makes them take
            # turns, and populate_existing re-reads what the last one committed, so a
            # run that ended earlier cannot move the end back.
            query = query.with_for_update().populate_existing()
        return query.first()

    def _open_session_root(
        self,
        tracer: InternalTraceService,
        session_id: str,
    ) -> bytes:
        """The session's root span id, adding the AGENT root span to this flush when it
        is the session's first run. It is named for the caller, the part of the session
        id before ":" (`onboarding_analysis:<job id>` gives `onboarding_analysis`).

        Two first runs of one session at the same moment would each add one: callers
        send a session's first run alone (the onboarding job does).
        """
        root_span_id = session_root_span_id(session_id)
        if self._session_root(tracer, root_span_id) is None:
            caller = session_id.split(":", 1)[0] or "system task prompts"
            root = tracer.start_agent_span(
                name=caller,
                agent_name=caller,
                session_id=session_id,
            )
            root.span_id = root_span_id
            tracer.end_span(root)
        return root_span_id

    def _extend_session_root(
        self,
        tracer: InternalTraceService,
        root_span_id: Optional[bytes],
        span: TraceSpanBuilder,
    ) -> None:
        """Stretch the session's root span to end with its latest run. Never fails the run."""
        if root_span_id is None or span.end_time is None:
            return
        try:
            end_ns = int(span.end_time.timestamp() * 1e9)
            end_time = timestamp_ns_to_datetime(end_ns)
            root = self._session_root(tracer, root_span_id, lock=True)
            if root is None or root.end_time >= end_time:
                self.db_session.rollback()
                return
            root.end_time = end_time
            root.raw_data = {**root.raw_data, "endTimeUnixNano": str(end_ns)}
            self.db_session.commit()
        except Exception:
            logger.exception("Failed to extend the session's root span")
            self.db_session.rollback()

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

    def record_session_summary(
        self,
        session_id: str,
        summary: SystemTaskSessionSummary,
    ) -> None:
        """Record what a session's caller did, as the chatbot's trace records a turn: the
        root span covers the whole job (start to end, its input, output and status) and
        each reported step becomes a CHAIN span under it, beside the model calls.

        The root is written again with the summary, since a stored span is not updated in
        place; a step already recorded (a retried summary) is not written twice.
        """
        tracer = InternalTraceService(
            self.db_session,
            task_id=ARTHUR_SYSTEM_TASK_ID,
            service_name="system task prompt",
            trace_id=trace_id_from_session_id(session_id),
        )
        root_span_id = session_root_span_id(session_id)
        start_ns = int(summary.started_at.timestamp() * 1e9)
        end_ns = int(summary.ended_at.timestamp() * 1e9)
        existing = self._session_root(tracer, root_span_id)
        if existing is not None:
            # Stored times are naive local times (`timestamp_ns_to_datetime`).
            start_ns = min(start_ns, int(existing.start_time.timestamp() * 1e9))
            end_ns = max(end_ns, int(existing.end_time.timestamp() * 1e9))
            self.db_session.delete(existing)

        caller = session_id.split(":", 1)[0] or "system task prompts"
        root = tracer.start_agent_span(
            name=caller,
            agent_name=caller,
            session_id=session_id,
        )
        root.span_id = root_span_id
        root.set_attribute(SpanAttributes.INPUT_VALUE, json.dumps(summary.input))
        root.set_attribute(SpanAttributes.INPUT_MIME_TYPE, "application/json")
        root.set_attribute(SpanAttributes.OUTPUT_VALUE, json.dumps(summary.output))
        root.set_attribute(SpanAttributes.OUTPUT_MIME_TYPE, "application/json")
        root.start_time, root.end_time = _utc(start_ns), _utc(end_ns)
        root.status = (
            Status(code=Status.STATUS_CODE_OK)
            if summary.status == "ok"
            else Status(
                code=Status.STATUS_CODE_ERROR,
                message=summary.status_message or "",
            )
        )

        for index, step in enumerate(summary.steps):
            step_span_id = session_step_span_id(session_id, index, step.name)
            if self._session_root(tracer, step_span_id) is not None:
                continue
            span = TraceSpanBuilder(tracer.trace_id, root_span_id, step_span_id)
            span.name = step.name
            span.set_attribute(SpanAttributes.OPENINFERENCE_SPAN_KIND, "CHAIN")
            span.set_attribute(SpanAttributes.SESSION_ID, session_id)
            span.set_attribute(SpanAttributes.OUTPUT_VALUE, json.dumps(step.attributes))
            span.set_attribute(SpanAttributes.OUTPUT_MIME_TYPE, "application/json")
            span.start_time, span.end_time = step.started_at, step.ended_at
            span.status = Status(code=Status.STATUS_CODE_OK)
            tracer.spans.append(span)
        tracer.flush()
        # Writing a span adds one to its trace's span count, and the root was already
        # counted when the session's first run wrote it.
        trace_id = tracer.trace_id.hex()
        self.db_session.query(DatabaseTraceMetadata).filter(
            DatabaseTraceMetadata.trace_id == trace_id,
        ).update(
            {
                DatabaseTraceMetadata.span_count: self.db_session.query(DatabaseSpan)
                .filter(DatabaseSpan.trace_id == trace_id)
                .count(),
            },
            synchronize_session=False,
        )
        self.db_session.commit()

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
