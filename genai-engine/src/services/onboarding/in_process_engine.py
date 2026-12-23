"""The analysis's engine inside the GenAI Engine: the task's traces read through the
trace routes' repository calls, and the tool loops' model calls on the saved prompts of
the Arthur system task, each recorded as an LLM span."""

import copy
import json
import logging
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

import litellm
from arthur_common.models.common_schemas import (
    PaginationParameters,
    VariableTemplateValue,
)
from arthur_common.models.enums import PaginationSortMethod
from arthur_common.models.llm_model_providers import (
    LLMConfigSettings,
    LLMTool,
    MessageRole,
    ModelProvider,
    OpenAIMessage,
    ToolCall,
    ToolCallFunction,
    ToolChoiceEnum,
)
from arthur_common.models.request_schemas import TraceQueryRequest
from fastapi import HTTPException
from litellm.llms.anthropic.common_utils import AnthropicModelInfo
from litellm.utils import (
    supports_native_structured_output,
    type_to_response_format_param,
)
from openinference.semconv.trace import SpanAttributes
from pydantic import BaseModel
from sqlalchemy.orm import Session

from clients.llm.llm_client import LLMClient
from clients.trace_providers import EngineSource, SentTraceSource, TraceSource
from repositories.agentic_prompts_repository import AgenticPromptRepository
from repositories.continuous_evals_repository import ContinuousEvalsRepository
from repositories.metrics_repository import MetricRepository
from repositories.model_provider_repository import ModelProviderRepository
from repositories.span_repository import SpanRepository
from repositories.tasks_metrics_repository import TasksMetricsRepository
from schemas.agentic_prompt_schemas import AgenticPrompt
from schemas.internal_schemas import Span, Task
from schemas.request_schemas import PromptCompletionRequest
from schemas.response_schemas import SpanListResponse, TraceListResponse
from services.onboarding.analysis_explore import (
    AGENT_PROMPT_NAME,
    EXPLORE_NAME,
    READER_PROMPT_NAME,
)
from services.prompt.chat_completion_service import (
    ChatCompletionService,
    CompletionParamsHook,
)
from services.prompt.prompt_caching import (
    apply_conversation_caching,
    system_prompt_cache_key,
)
from services.trace.internal_trace_service import (
    InternalTraceService,
    TraceSpanBuilder,
)
from utils.constants import (
    ARTHUR_SYSTEM_TASK_ID,
    PRODUCTION_TAG,
    SYSTEM_ORG_ID,
)

engine_logger = logging.getLogger(__name__)

# A timeout, a prompt too long for the model's window (which the completions route
# answers 413) and a rate limit are retried; any other 4xx is not.
_RETRYABLE_CLIENT_ERRORS = {408, 413, 429}
# Appended to the system message when the request cannot carry the reply's shape.
SHAPE_IN_WORDS = (
    "When you are done calling tools, reply with your answer as one JSON object in "
    "this shape and nothing else:\n{schema}"
)


class PromptCompletion(BaseModel):
    content: str
    cost_usd: float
    input_tokens: int = 0
    output_tokens: int = 0
    tool_calls: list[ToolCall] = []


class DefaultModel(BaseModel):
    provider: str
    model_name: str


class TaskEval(BaseModel):
    name: str
    eval_name: Optional[str] = None
    description: Optional[str] = None
    enabled: bool


class PromptRejected(Exception):
    """The call was refused (as the completions route answers a 4xx other than a
    timeout, a rate limit or a prompt too long): the same call would be refused again.
    """

    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


# How long the analysis's instructions stay cached between runs, on Anthropic.
SYSTEM_PROMPT_CACHE_TTL = "1h"

TRACES_PATH = "/api/v1/traces"
SPANS_PATH = "/api/v1/traces/spans"
_QUERY_PARAMS = {
    "task_ids",
    "page",
    "page_size",
    "start_time",
    "end_time",
    "status_code",
    "span_types",
}


class TaskTraceReader:
    """The trace routes `TraceRead` asks for, answered in-process for one task with the
    same repository calls and response models. A query naming another task is
    refused."""

    def __init__(self, db_session: Session, task: Task) -> None:
        self.task = task
        self.span_repo = SpanRepository(
            db_session,
            TasksMetricsRepository(db_session),
            MetricRepository(db_session),
        )

    def get(self, path: str, params: Mapping[str, Any]) -> Any:
        if path == TRACES_PATH:
            filters, pagination = self._query(params)
            count, traces = self.span_repo.get_traces_metadata(
                filters=filters,
                pagination_parameters=pagination,
                user_ids=filters.user_ids,
                include_spans=False,
            )
            return TraceListResponse(
                count=count,
                traces=[t._to_metadata_response_model() for t in traces],
            ).model_dump(mode="json", exclude_none=True)
        if path == SPANS_PATH:
            filters, pagination = self._query(params)
            spans, count = self.span_repo.query_spans(
                sort=pagination.sort or PaginationSortMethod.DESCENDING,
                page=pagination.page,
                page_size=pagination.page_size,
                include_metrics=False,
                compute_new_metrics=False,
                filters=filters,
            )
            return SpanListResponse(
                count=count,
                spans=[s._to_metadata_response_model() for s in spans],
            ).model_dump(mode="json", exclude_none=True)
        raise ValueError(f"The analysis does not read {path}.")

    def _query(
        self,
        params: Mapping[str, Any],
    ) -> tuple[TraceQueryRequest, PaginationParameters]:
        unknown = set(params) - _QUERY_PARAMS
        if unknown:
            raise ValueError(f"The analysis does not filter on {sorted(unknown)}.")
        if str(params.get("task_ids")) != self.task.id:
            raise PermissionError(
                "The analysis reads only the task it was started for.",
            )
        filters = TraceQueryRequest.model_validate(
            {
                "task_ids": [self.task.id],
                "start_time": params.get("start_time"),
                "end_time": params.get("end_time"),
                "status_code": (
                    [params["status_code"]] if params.get("status_code") else None
                ),
                "span_types": (
                    [params["span_types"]] if params.get("span_types") else None
                ),
            },
        )
        return filters, PaginationParameters(
            sort=PaginationSortMethod.DESCENDING,
            page=int(params.get("page", 0)),
            page_size=int(params["page_size"]),
        )


class ExternalTraceReader:
    """Reads an external agent's traces, which the ML engine sends in the request."""

    def __init__(self, traces: list[dict[str, Any]]) -> None:
        self.traces = sorted(
            ({k: v for k, v in trace.items() if k != "spans"} for trace in traces),
            key=lambda trace: self._time(trace.get("start_time")),
            reverse=True,
        )
        self.spans = sorted(
            (
                self._in_utc(Span.model_validate(span))
                for trace in traces
                for span in trace.get("spans") or []
            ),
            key=lambda span: span.start_time,
            reverse=True,
        )
        # Each trace's spans, built once: a trace filter reads only its own.
        self.by_trace: dict[str, list[Span]] = {}
        for span in self.spans:
            self.by_trace.setdefault(span.trace_id, []).append(span)

    def get(self, path: str, params: Mapping[str, Any]) -> Any:
        if path not in (TRACES_PATH, SPANS_PATH):
            raise ValueError(f"The analysis does not read {path}.")
        unknown = set(params) - _QUERY_PARAMS
        if unknown:
            raise ValueError(f"The analysis does not filter on {sorted(unknown)}.")
        start = self._time(params.get("start_time"))
        end = self._time(params.get("end_time"), default=datetime.max)
        if path == TRACES_PATH:
            traces = [
                trace
                for trace in self.traces
                if start <= self._time(trace.get("start_time")) <= end
                and self._matches(trace["trace_id"], params)
            ]
            return {
                "count": len(traces),
                "traces": [
                    {k: v for k, v in trace.items() if v is not None}
                    for trace in self._page(traces, params)
                ],
            }
        spans = [span for span in self.spans if start <= span.start_time <= end]
        return SpanListResponse(
            count=len(spans),
            spans=[
                span._to_metadata_response_model() for span in self._page(spans, params)
            ],
        ).model_dump(mode="json", exclude_none=True)

    @staticmethod
    def _in_utc(span: Span) -> Span:
        """`span` with a time sent without an offset read as UTC, as the window's are:
        times with and without one cannot be compared."""
        for field in ("start_time", "end_time"):
            moment = getattr(span, field)
            if moment.tzinfo is None:
                setattr(span, field, moment.replace(tzinfo=timezone.utc))
        return span

    def _time(self, value: Any, default: datetime = datetime.min) -> datetime:
        if not value:
            return default.replace(tzinfo=timezone.utc)
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)

    def _matches(self, trace_id: str, params: Mapping[str, Any]) -> bool:
        if not params.get("status_code") and not params.get("span_types"):
            return True
        spans = self.by_trace.get(trace_id, [])
        if params.get("status_code") and not any(
            span.status_code == params["status_code"] for span in spans
        ):
            return False
        return not params.get("span_types") or any(
            span.span_kind == params["span_types"] for span in spans
        )

    def _page(self, rows: list[Any], params: Mapping[str, Any]) -> list[Any]:
        page, page_size = int(params.get("page", 0)), int(params["page_size"])
        return rows[page * page_size : (page + 1) * page_size]


def recorded_input_messages(
    renderer: ChatCompletionService,
    messages: list[OpenAIMessage],
    variables: Optional[list[VariableTemplateValue]],
) -> list[OpenAIMessage]:
    """The prompt's messages rendered as the provider is sent them, on a copy. A template
    that does not render is recorded as written: recording never fails the run."""
    if not variables:
        return copy.deepcopy(messages)
    try:
        return renderer.replace_variables(
            {v.name: v.value for v in variables},
            copy.deepcopy(messages),
        )
    except Exception:
        engine_logger.exception("Failed to render the prompt's messages for its span")
        return copy.deepcopy(messages)


class InProcessEngine:
    """`AnalysisEngine` inside the GenAI Engine: the task's traces, or the traces sent
    with the request when there is no task. Each model call is recorded as an LLM span
    under `parent`."""

    def __init__(
        self,
        db_session: Session,
        task: Optional[Task],
        tracer: InternalTraceService,
        versions: Optional[Mapping[str, str]] = None,
        reader: Optional[TaskTraceReader | ExternalTraceReader] = None,
    ) -> None:
        if reader is None:
            if task is None:
                raise ValueError("The analysis reads a task's traces or traces sent.")
            reader = TaskTraceReader(db_session, task)
        self.db_session = db_session
        self.task = task
        self.tracer = tracer
        self.reader = reader
        self.prompts = AgenticPromptRepository(db_session)
        self.chat_completion_service = ChatCompletionService()
        # The version or tag to run, by prompt name; `production` for any not named.
        self.versions = dict(versions or {})
        self.parent: Optional[TraceSpanBuilder] = None
        # Read once, on the analysis's own thread, before any model call runs on another.
        self._runnable: dict[str, tuple[AgenticPrompt, LLMClient]] = {}

    def _done_reading(self) -> None:
        """Ends the read's transaction, so the run holds no connection while it waits on
        model calls: its progress lines and tool reads take theirs from the same pool.
        Nothing is written on this session until the run ends."""
        self.db_session.rollback()

    def get(self, path: str, params: Mapping[str, Any]) -> Any:
        try:
            return self.reader.get(path, params)
        finally:
            self._done_reading()

    def default_model(self) -> Optional[DefaultModel]:
        try:
            default = ModelProviderRepository(
                self.db_session,
            ).get_default_model_provider()
        finally:
            self._done_reading()
        if not default.provider or not default.model_name:
            return None
        return DefaultModel(
            provider=default.provider.value,
            model_name=default.model_name,
        )

    def task_rules(self, task_id: Optional[str]) -> list[dict[str, Any]]:
        if self.task is None:
            return []
        return [
            rule.model_dump(mode="json")
            for rule in self.task._to_response_model().rules
        ]

    def task_evals(self, task_id: Optional[str]) -> list[TaskEval]:
        if task_id is None:
            return []
        try:
            evals, _ = ContinuousEvalsRepository(
                self.db_session,
            ).list_continuous_evals(task_id)
        finally:
            self._done_reading()
        return [
            TaskEval(
                name=e.name,
                eval_name=e.llm_eval_name,
                description=e.description,
                enabled=e.enabled,
            )
            for e in evals
        ]

    def trace_source(self) -> TraceSource:
        """Each read opens its own database session, so the tools may run beside one
        another. The traces sent with the request when there is no task: already in
        memory."""
        if isinstance(self.reader, ExternalTraceReader):
            return SentTraceSource(self.reader.spans)
        if self.task is None:
            raise ValueError("The analysis reads a task's traces or traces sent.")
        return EngineSource(self.task.id, self.task.org_id)

    def agent_prompt(self) -> AgenticPrompt:
        """Read once: every model call of the run uses the same version."""
        return self._runnable_prompt(AGENT_PROMPT_NAME)[0]

    def reader_prompt(self) -> AgenticPrompt:
        """Read before any sub-agent starts: the sub-agents run on other threads, which
        do not use this engine's database session."""
        return self._runnable_prompt(READER_PROMPT_NAME)[0]

    def _runnable_prompt(self, name: str) -> tuple[AgenticPrompt, LLMClient]:
        if name not in self._runnable:
            try:
                saved, llm_client, _ = self.prompts.runnable_prompt(
                    ARTHUR_SYSTEM_TASK_ID,
                    name,
                    self.versions.get(name, PRODUCTION_TAG),
                )
            finally:
                self._done_reading()
            self._runnable[name] = saved, llm_client
        return self._runnable[name]

    def run_tools(
        self,
        messages: list[OpenAIMessage],
        variables: Mapping[str, str],
        tools: list[LLMTool],
        answer_only: bool = False,
        parent: Optional[TraceSpanBuilder] = None,
        saved: str = AGENT_PROMPT_NAME,
        name: str = EXPLORE_NAME,
        response_format: Optional[type[BaseModel]] = None,
    ) -> PromptCompletion:
        """One model call of a tool loop on the model and settings of the saved prompt
        `saved`. The request carries a cache breakpoint on its last message, which the
        next call reads back. With `answer_only` the tools stay on the request, so their
        cache holds, but the model may call none of them; Bedrock refuses a tool choice
        of none, so there a call the reply still makes is not run (`answer_now`)."""
        try:
            prompt_as_saved, llm_client = self._runnable_prompt(saved)
            provider = prompt_as_saved.require_configured_provider()
        except Exception as e:
            raise _as_route_answers(e) from None
        none_callable = answer_only and provider != ModelProvider.BEDROCK
        saved_config = prompt_as_saved.config or LLMConfigSettings.model_validate({})
        # On Bedrock a saved choice that forces a tool call is lifted instead, so the
        # reply can be the answer.
        answer_choice = (
            ToolChoiceEnum.NONE
            if none_callable
            else (
                ToolChoiceEnum.AUTO
                if answer_only and saved_config.tool_choice is not None
                else None
            )
        )
        prompt = prompt_as_saved.model_copy(
            update={
                "name": name,
                "messages": copy.deepcopy(messages),
                "tools": tools,
                # The answer's shape is the code's, never the saved version's.
                "config": saved_config.model_copy(
                    update={
                        "response_format": None,
                        **({"tool_choice": answer_choice} if answer_choice else {}),
                    },
                ),
            },
        )
        return self._run(
            prompt,
            llm_client,
            lambda completion_params: apply_conversation_caching(
                _with_response_format(
                    completion_params,
                    response_format,
                    native=shape_is_native(provider, prompt.model_name),
                ),
                provider=provider,
                model_name=prompt.model_name,
                cache_key=system_prompt_cache_key(name),
                system_ttl=SYSTEM_PROMPT_CACHE_TTL,
            ),
            variables,
            parent or self.parent,
        )

    def _run(
        self,
        prompt: AgenticPrompt,
        llm_client: LLMClient,
        prepare_params: CompletionParamsHook | None,
        variables: Mapping[str, str],
        parent: Optional[TraceSpanBuilder],
    ) -> PromptCompletion:
        completion_request = PromptCompletionRequest(
            variables=[
                VariableTemplateValue(name=name, value=value)
                for name, value in variables.items()
            ],
            stream=False,
        )
        if parent is None:
            raise RuntimeError("A prompt runs within a step of the analysis.")
        tracer = self.tracer
        span = tracer.start_llm_span(
            parent,
            model_name=prompt.model_name,
            model_provider=str(prompt.model_provider),
        )
        span.name = prompt.name
        span.set_attribute(SpanAttributes.LLM_PROMPT_TEMPLATE_VERSION, prompt.version)
        span.set_attribute(
            SpanAttributes.METADATA,
            json.dumps({"prompt_name": prompt.name, "prompt_version": prompt.version}),
        )
        tracer.set_llm_input_messages(
            span,
            recorded_input_messages(
                self.chat_completion_service,
                prompt.messages,
                completion_request.variables,
            ),
        )
        if prompt.tools:
            tracer.set_llm_tools(span, prompt.tools)
        try:
            response = self.chat_completion_service.run_chat_completion(
                prompt,
                llm_client,
                completion_request,
                org_id=SYSTEM_ORG_ID,
                prepare_params=prepare_params,
            )
        except Exception as e:
            status = f" {e.status_code}" if isinstance(e, HTTPException) else ""
            tracer.end_span_with_error(span, f"{type(e).__name__}{status}")
            raise _as_route_answers(e) from None
        for attribute, tokens in (
            (SpanAttributes.LLM_TOKEN_COUNT_PROMPT, response.input_tokens),
            (SpanAttributes.LLM_TOKEN_COUNT_COMPLETION, response.output_tokens),
            (SpanAttributes.LLM_TOKEN_COUNT_TOTAL, response.total_tokens),
            (
                SpanAttributes.LLM_TOKEN_COUNT_PROMPT_DETAILS_CACHE_READ,
                response.cache_read_tokens,
            ),
            (
                SpanAttributes.LLM_TOKEN_COUNT_PROMPT_DETAILS_CACHE_WRITE,
                response.cache_write_tokens,
            ),
        ):
            if tokens is not None:
                span.set_attribute(attribute, tokens)
        content = response.content or ""
        tool_calls = [
            ToolCall(
                id=call.id,
                type="function",
                function=ToolCallFunction(
                    name=call.function.name or "",
                    arguments=call.function.arguments or "{}",
                ),
            )
            for call in response.tool_calls or []
        ]
        tracer.set_llm_response(
            span,
            content=content,
            tool_calls=tool_calls,
            output_envelope="raw" if content.lstrip().startswith("{") else "text",
        )
        try:
            cost = float(response.cost)
        except (TypeError, ValueError):
            cost = 0.0
        else:
            span.set_attribute(SpanAttributes.LLM_COST_TOTAL, cost)
        tracer.end_span(span)
        return PromptCompletion(
            content=content,
            cost_usd=cost,
            input_tokens=response.input_tokens or 0,
            output_tokens=response.output_tokens or 0,
            tool_calls=tool_calls,
        )


def shape_is_native(provider: ModelProvider, model_name: str) -> bool:
    """Whether LiteLLM sends a response format beside tools as the provider's own
    structured output. Where it does not (Claude through Anthropic, Vertex AI or
    Bedrock, and Bedrock's other models), it stands the format in as one more tool,
    `json_tool_call`, and forces the model to call it when the request names no tool
    choice: the model could then call none of its own. A model LiteLLM cannot look up
    is taken as not native."""
    try:
        if provider == ModelProvider.BEDROCK:
            return bool(supports_native_structured_output(model_name, provider.value))
        if provider == ModelProvider.ANTHROPIC or (
            provider == ModelProvider.VERTEX_AI and "claude" in model_name.lower()
        ):
            return bool(
                AnthropicModelInfo.supports_model_capability(
                    model_name,
                    "supports_native_structured_output",
                    provider.value,
                ),
            )
    except Exception:
        return False
    return True


def _with_response_format(
    completion_params: dict[str, Any],
    response_format: Optional[type[BaseModel]],
    native: bool = True,
) -> dict[str, Any]:
    """`completion_params` asking for replies in the shape of `response_format`, sent
    as the JSON schema, not the class: given the class, the client raises on a reply
    that does not fit, so a reply cut short would be lost with its cost instead of
    sent back to be corrected. Unless `native`, the schema is told in words at the end
    of the system message instead."""
    if response_format is None:
        return completion_params
    shape = type_to_response_format_param(response_format)
    if native or shape is None:
        completion_params["response_format"] = shape
        return completion_params
    words = SHAPE_IN_WORDS.format(schema=json.dumps(shape["json_schema"]["schema"]))
    messages = completion_params.setdefault("messages", [])
    system = [m for m in messages if m.get("role") == MessageRole.SYSTEM.value]
    if not system:
        messages.insert(0, {"role": MessageRole.SYSTEM.value, "content": words})
    elif isinstance(content := system[-1].get("content"), list):
        content.append({"type": "text", "text": words})
    else:
        system[-1]["content"] = f"{content or ''}\n\n{words}".lstrip()
    return completion_params


def _as_route_answers(error: Exception) -> Exception:
    """`error` as the saved-prompt completions route classes it: `PromptRejected` when
    the same call would be refused again, else as it is, to be retried."""
    if isinstance(error, HTTPException):
        code = error.status_code
        if 400 <= code < 500 and code not in _RETRYABLE_CLIENT_ERRORS:
            return PromptRejected(code)
        return error
    if isinstance(error, (litellm.AuthenticationError, ValueError)):
        return PromptRejected(400)
    return error
