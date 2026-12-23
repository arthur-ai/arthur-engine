"""Fixture traces and a fake engine for the onboarding analysis tests.

Rows are shaped like the GenAI Engine's trace list, with trace-level aggregates taken
over every span, GUARDRAIL ones included, as the engine stores them. `FakeEngine`
serves them on the trace addresses the analysis reads (`read`) and as the tools' trace
source, and answers the tool loop with canned replies, recording what it was sent.
`RecordingTracer` keeps the spans a run records instead of writing them, and `summary`
reads them back.
"""

import json
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from unittest.mock import MagicMock

from arthur_common.models.llm_model_providers import (
    LLMTool,
    OpenAIMessage,
    ToolCall,
)
from arthur_common.models.response_schemas import (
    NestedSpanWithMetricsResponse,
    TraceResponse,
)
from opentelemetry.proto.trace.v1.trace_pb2 import Status

from repositories.system_task_repository import onboarding_analysis_prompts
from schemas.agentic_prompt_schemas import AgenticPrompt
from schemas.onboarding_schemas import (
    OnboardingAnalysisRequest,
    OnboardingAnalysisResult,
    OnboardingReport,
)
from services.onboarding.analysis_explore import AGENT_PROMPT_NAME, READER_PROMPT_NAME
from services.onboarding.analysis_service import (
    DefaultModel,
    OnboardingAnalysis,
    PromptCompletion,
)
from services.onboarding.answer import ItemAnswer, RatingsAnswer, Strength
from services.onboarding.in_process_engine import TaskEval
from services.onboarding.report import MODEL_KEYS
from services.trace.internal_trace_service import (
    InternalTraceService,
    TraceSpanBuilder,
)
from tests.unit.services.trace_tools.fake_source import FakeTraceSource
from utils.constants import ARTHUR_SYSTEM_TASK_ID, PRODUCTION_TAG

NOW = datetime(2026, 11, 17, 12, 0, 0, tzinfo=timezone.utc)
TASK_ID = str(uuid.uuid4())

logger = logging.getLogger("test-onboarding-analysis")

POLICIES = [
    {
        "alias": "P1",
        "name": "Sensitive Data Policy",
        "description": None,
        "rules": [{"name": "pii", "metric_name": "pii_count", "measures": "PII seen"}],
    },
]

SURE = {
    "in_short": "A support assistant that the shop's customers ask about their orders.",
    "what_it_does": "Answers questions from an online shop's customers about orders.",
    "who_uses_it": "The shop's customers.",
    "data_it_touches": "Orders and refunds, which belong to people.",
    "what_it_can_change": "It can issue refunds.",
    "sure": True,
    "not_sure_about": "",
}


def _span(
    trace_id: str,
    name: str,
    kind: str | None,
    start: datetime,
    seconds: float = 1.0,
    parent: str | None = None,
    status: str = "Ok",
    tokens: int | None = None,
    cost: float | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    attributes: dict[str, Any] = {}
    if model:
        attributes["llm"] = {"model_name": model}
    return {
        "id": str(uuid.uuid4()),
        "trace_id": trace_id,
        "span_id": uuid.uuid4().hex[:16],
        "parent_span_id": parent,
        "span_kind": kind,
        "span_name": name,
        "start_time": start.replace(tzinfo=None).isoformat(),
        "end_time": (start + timedelta(seconds=seconds))
        .replace(tzinfo=None)
        .isoformat(),
        "task_id": TASK_ID,
        "status_code": status,
        "raw_data": {"name": name, "attributes": attributes},
        "prompt_token_count": tokens,
        "completion_token_count": tokens,
        "total_token_count": 2 * tokens if tokens is not None else None,
        "prompt_token_cost": cost,
        "completion_token_cost": cost,
        "total_token_cost": 2 * cost if cost is not None else None,
    }


def _trace(
    trace_id: str,
    spans: list[dict[str, Any]],
    user_id: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """A trace row, aggregated over every span the way the GenAI Engine stores it."""
    start = min(s["start_time"] for s in spans)
    end = max(s["end_time"] for s in spans)

    def total(key: str) -> Any:
        values = [s[key] for s in spans if s[key] is not None]
        return sum(values) if values else None

    return {
        "trace_id": trace_id,
        "task_id": TASK_ID,
        "user_id": user_id,
        "session_id": session_id,
        "start_time": start,
        "end_time": end,
        "span_count": len(spans),
        "duration_ms": (
            datetime.fromisoformat(end) - datetime.fromisoformat(start)
        ).total_seconds()
        * 1000,
        "prompt_token_count": total("prompt_token_count"),
        "completion_token_count": total("completion_token_count"),
        "total_token_count": total("total_token_count"),
        "prompt_token_cost": total("prompt_token_cost"),
        "completion_token_cost": total("completion_token_cost"),
        "total_token_cost": total("total_token_cost"),
        "spans": spans,
    }


def _days_ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


def _validate_only_trace(start: datetime) -> dict[str, Any]:
    """What one validate call with no traceparent leaves: a trace whose root is GUARDRAIL."""
    trace_id = uuid.uuid4().hex
    prompt = _span(
        trace_id,
        "guardrail.validate_prompt",
        "GUARDRAIL",
        start,
        seconds=0.2,
    )
    response = _span(
        trace_id,
        "guardrail.validate_response",
        "GUARDRAIL",
        start + timedelta(seconds=1),
        seconds=0.2,
        parent=prompt["span_id"],
    )
    return _trace(trace_id, [prompt, response])


def _agent_trace(
    start: datetime,
    user: str = "user-1",
    session: str = "session-1",
    failed: bool = False,
) -> dict[str, Any]:
    trace_id = uuid.uuid4().hex
    root = _span(trace_id, "support_agent", "AGENT", start, seconds=4)
    llm = _span(
        trace_id,
        "ChatOpenAI",
        "LLM",
        start + timedelta(seconds=1),
        parent=root["span_id"],
        tokens=100,
        cost=0.01,
        model="gpt-4o",
    )
    tool = _span(
        trace_id,
        "lookup_order",
        "TOOL",
        start + timedelta(seconds=2),
        parent=root["span_id"],
        status="Error" if failed else "Ok",
    )
    return _trace(trace_id, [root, llm, tool], user_id=user, session_id=session)


def _support_trace(
    days: float,
    user: str,
    session: str,
    failed: bool = False,
    system: str | None = "You are a support agent for an online shop.",
    guardrail: str | None = None,
    tools: bool = True,
) -> dict[str, Any]:
    trace_id = uuid.uuid4().hex
    start = _days_ago(days)
    root = _span(trace_id, "support_agent", "AGENT", start, seconds=5)
    llm = _span(
        trace_id,
        "plan",
        "LLM",
        start + timedelta(seconds=1),
        parent=root["span_id"],
        tokens=100,
        cost=0.01,
        model="gpt-4o-mini",
    )
    messages = [{"message": {"role": "user", "content": "Refund order 4411 please"}}]
    if system:
        messages.insert(0, {"message": {"role": "system", "content": system}})
    llm["raw_data"]["attributes"]["llm"]["input_messages"] = messages
    lookup = _span(
        trace_id,
        "lookup_order",
        "TOOL",
        start + timedelta(seconds=2),
        parent=root["span_id"],
    )
    refund = _span(
        trace_id,
        "issue_refund",
        "TOOL",
        start + timedelta(seconds=3),
        parent=root["span_id"],
        status="Error" if failed else "Ok",
    )
    spans = [root, llm, lookup, refund] if tools else [root, llm]
    if guardrail:
        spans.append(
            _span(
                trace_id,
                guardrail,
                "GUARDRAIL",
                start + timedelta(seconds=4),
                parent=root["span_id"],
            ),
        )
    return _trace(trace_id, spans, user_id=user, session_id=session)


def _rows(n: int = 24, **kwargs: Any) -> list[dict[str, Any]]:
    return [
        _support_trace(
            i % 20,
            f"user-{i % 6}",
            f"session-{i % 8}",
            failed=i % 7 == 0,
            **kwargs,
        )
        for i in range(n)
    ]


def _recommendation(strength: str = "recommended") -> str:
    return json.dumps(
        {
            "items": [
                {
                    "key": key,
                    "strength": strength,
                    "reason": "The agent changes records for customers.",
                }
                for key in MODEL_KEYS
            ],
            "policies": [
                {"alias": "P1", "strength": "consider", "reason": "It handles people."},
            ],
        },
    )


def shipped_agent_prompt(**changes: Any) -> AgenticPrompt:
    """The agent prompt as Arthur seeds it, as a saved version reads, with `changes`."""
    return _shipped(AGENT_PROMPT_NAME, **changes)


def shipped_reader_prompt(**changes: Any) -> AgenticPrompt:
    """The sub-agent prompt as Arthur seeds it, as a saved version reads, with `changes`."""
    return _shipped(READER_PROMPT_NAME, **changes)


def _shipped(name: str, **changes: Any) -> AgenticPrompt:
    seeded = onboarding_analysis_prompts()[name]
    return AgenticPrompt(
        name=name,
        model_name=seeded.model_name,
        model_provider=seeded.model_provider,
        messages=seeded.messages,
        tools=seeded.tools,
        tags=[PRODUCTION_TAG],
        created_at=NOW,
    ).model_copy(update=changes)


def _ms(span: Mapping[str, Any]) -> float:
    return (
        datetime.fromisoformat(span["end_time"])
        - datetime.fromisoformat(span["start_time"])
    ).total_seconds() * 1000


def _nested(span: Mapping[str, Any], children: list[Any]) -> Any:
    start = datetime.fromisoformat(span["start_time"])
    return NestedSpanWithMetricsResponse.model_validate(
        {
            **span,
            "start_time": start,
            "end_time": datetime.fromisoformat(span["end_time"]),
            "created_at": start,
            "updated_at": start,
            "children": children,
        },
    )


def _as_trace(row: Mapping[str, Any]) -> TraceResponse:
    """A fixture row as a trace source returns it: its spans nested by parent."""

    def build(parent: str | None) -> list[Any]:
        return [
            _nested(s, build(s["span_id"]))
            for s in row["spans"]
            if s["parent_span_id"] == parent
        ]

    return TraceResponse(
        trace_id=row["trace_id"],
        start_time=datetime.fromisoformat(row["start_time"]),
        end_time=datetime.fromisoformat(row["end_time"]),
        root_spans=build(None),
    )


class FakeEngine:
    """Serves `rows` as the GenAI Engine's trace addresses and trace source would, and
    answers the tool loop: each entry of `replies` is the tool calls of one model
    reply, or its text when it calls none; when they run out, or when it is asked to answer with no tool call, it
    answers with the JSON of `answer` (SURE and `recommendation` unless given, each
    policy the first message gives decided as its first policy is) and `said` as its
    first check's reason. Asked to rate some checks again, it rates each of them
    `rated`, or replies `ratings_reply` when a test gives one."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        replies: list[list[ToolCall] | str] | None = None,
        said: str = "",
        answer: Mapping[str, Any] | None = None,
        recommendation: str | None = None,
        asked: bool = True,
        model: DefaultModel | None = DefaultModel(
            provider="anthropic",
            model_name="claude",
        ),
    ) -> None:
        self.rows = rows
        self.replies = list(replies or [])
        self.said = said
        self.answer = answer
        # Whether the light span rows carry an input (they do unless a test says not).
        self.asked_content = asked
        self.recommendation = recommendation or _recommendation()
        # How it rates the checks it is asked to rate again, and the reply it gives
        # in their place when a test sets one, as it is.
        self.rated: Strength = "recommended"
        self.rated_reason = "The traces show it."
        self.ratings_reply: str | None = None
        self.model = model
        self.sent: list[tuple[list[OpenAIMessage], dict[str, str], list[LLMTool]]] = []
        # The span a model call is recorded under; the fake records none.
        self.parent: Any = None
        self.whole_read: list[str] = []
        # For each model call, whether it was asked to answer with no tool call, and
        # the shape its reply was asked to take.
        self.answer_only: list[bool] = []
        self.response_formats: list[Any] = []
        self.asked: list[str] = []
        self.params: list[dict[str, Any]] = []
        # The saved agent prompt the run is given, and the sub-agent prompt.
        self.saved_prompt = shipped_agent_prompt()
        self.saved_reader = shipped_reader_prompt()
        # What a sub-agent is asked and how it answers (`sub_agent_reply`), by thread: the
        # sub-agents of one reply run beside one another.
        self.sub_agent_sent: list[tuple[list[OpenAIMessage], dict[str, str], Any]] = []
        self.sub_agent_parents: list[Any] = []
        # The saved prompt each sub-agent call names: the one the engine runs it on.
        self.sub_agent_saved: list[str] = []
        self._lock = threading.Lock()

    def default_model(self) -> DefaultModel | None:
        return self.model

    def get(self, path: str, params: Mapping[str, Any]) -> Any:
        self.asked.append(path)
        self.params.append(dict(params))
        newest = sorted(self.rows, key=lambda r: r["start_time"], reverse=True)
        if path == "/api/v1/traces":
            # The trace list's filters: a trace holding a span of that status or kind.
            if params.get("status_code"):
                newest = [
                    r
                    for r in newest
                    if any(
                        s["status_code"] == params["status_code"] for s in r["spans"]
                    )
                ]
            if params.get("span_types"):
                newest = [
                    r
                    for r in newest
                    if any(s["span_kind"] == params["span_types"] for s in r["spans"])
                ]
            # The window: a trace whose start is in it.
            newest = [
                r
                for r in newest
                if params.get("start_time", "")[:19]
                <= r["start_time"][:19]
                <= params.get("end_time", "9999")[:19]
            ]
            size, page = params["page_size"], params.get("page", 0)
            return {
                "count": len(newest),
                "traces": [
                    {k: v for k, v in r.items() if k != "spans"}
                    for r in newest[page * size : (page + 1) * size]
                ],
            }
        if path == "/api/v1/traces/spans":
            spans = [
                {
                    **s,
                    "duration_ms": _ms(s),
                    "input_content": (
                        f"asked {s['span_name']}" if self.asked_content else None
                    ),
                }
                for r in newest
                # The window, read as the trace list does: the trace starts in it.
                if params.get("start_time", "")[:19]
                <= r["start_time"][:19]
                <= params.get("end_time", "9999")[:19]
                for s in r["spans"]
            ]
            size = params["page_size"]
            return {"spans": spans[params["page"] * size : (params["page"] + 1) * size]}
        trace_id = path.rsplit("/", 1)[-1]
        self.whole_read.append(trace_id)
        [row] = [r for r in self.rows if r["trace_id"] == trace_id]
        return {"root_spans": row["spans"]}

    def task_rules(self, task_id: str) -> list[dict[str, Any]]:
        return []

    def task_evals(self, task_id: str) -> list[TaskEval]:
        return []

    def trace_source(self) -> FakeTraceSource:
        return FakeTraceSource([_as_trace(r) for r in self.rows])

    def agent_prompt(self) -> AgenticPrompt:
        return self.saved_prompt

    def reader_prompt(self) -> AgenticPrompt:
        return self.saved_reader

    def sub_agent_reply(
        self,
        variables: Mapping[str, str],
        answer_only: bool,
        calls: int,
    ) -> PromptCompletion:
        """A sub-agent's reply: its report at once. `calls` is how many model calls this
        sub-agent made before this one."""
        return PromptCompletion(
            content=f"- Refunds fail on old orders. Task: {variables['task']}",
            cost_usd=0.02,
        )

    def run_tools(
        self,
        messages: list[OpenAIMessage],
        variables: Mapping[str, str],
        tools: list[LLMTool],
        answer_only: bool = False,
        parent: Any = None,
        saved: str = AGENT_PROMPT_NAME,
        name: str = "",
        response_format: Any = None,
    ) -> PromptCompletion:
        if saved == READER_PROMPT_NAME or name == "onboarding_read_traces":
            with self._lock:
                self.sub_agent_sent.append((list(messages), dict(variables), tools))
                self.sub_agent_parents.append(parent)
                self.sub_agent_saved.append(saved)
                calls = sum(
                    1
                    for _, sent, _ in self.sub_agent_sent
                    if sent.get("task") == variables.get("task")
                )
            assert response_format is None
            return self.sub_agent_reply(variables, answer_only, calls - 1)
        self.sent.append((list(messages), dict(variables), tools))
        self.answer_only.append(answer_only)
        self.response_formats.append(response_format)
        # Asked to answer now, it answers, whatever calls it had left to make.
        if self.replies and not answer_only:
            reply = self.replies.pop(0)
            if isinstance(reply, str):
                return PromptCompletion(content=reply, cost_usd=0.01)
            return PromptCompletion(content="", cost_usd=0.01, tool_calls=reply)
        if isinstance(response_format, type) and issubclass(
            response_format,
            RatingsAnswer,
        ):
            return PromptCompletion(
                content=self.ratings_given(response_format),
                cost_usd=0.01,
            )
        return PromptCompletion(
            content=json.dumps(self.answer_given(variables)),
            cost_usd=0.01,
        )

    def ratings_given(self, shape: type[RatingsAnswer]) -> str:
        """Its reply when asked to rate again the checks the shape names."""
        if self.ratings_reply is not None:
            return self.ratings_reply
        item = shape.model_json_schema()["$defs"]["ItemAnswer"]
        return RatingsAnswer(
            items=[
                ItemAnswer(key=key, strength=self.rated, reason=self.rated_reason)
                for key in item["properties"]["key"]["enum"]
            ],
        ).model_dump_json()

    def answer_given(self, variables: Mapping[str, str]) -> dict[str, Any]:
        """The answer it replies with."""
        answer = dict(self.answer or {**SURE, **json.loads(self.recommendation)})
        if self.said and answer.get("items"):
            items = [dict(item) for item in answer["items"]]
            items[0]["reason"] = self.said
            answer["items"] = items
        decided = answer.get("policies")
        if isinstance(decided, list) and decided:
            # Each policy of the first message, as the first one given is decided: a
            # policy's line starts with its alias, and its rules' lines are indented.
            given = [
                line.split()[0]
                for line in variables.get("policies", "").splitlines()
                if line.strip() and not line.startswith(" ") and line != "(none)"
            ]
            answer["policies"] = [{**decided[0], "alias": alias} for alias in given]
        return answer


class RecordingTracer(InternalTraceService):
    """Keeps the spans each flush would write, in `flushed`, instead of writing them."""

    def __init__(self) -> None:
        super().__init__(
            MagicMock(),
            task_id=ARTHUR_SYSTEM_TASK_ID,
            service_name="test onboarding analysis",
        )
        self.flushed: list[list[TraceSpanBuilder]] = []

    def flush(self) -> None:
        self.flushed.append(list(self.spans))
        self.spans.clear()


def attribute(span: TraceSpanBuilder, key: str) -> Any:
    """The last value a span's attribute was set to, or None."""
    for kv in reversed(span.attributes):
        if kv.key == key:
            return getattr(kv.value, kv.value.WhichOneof("value"))
    return None


def summary(tracer: RecordingTracer) -> dict[str, Any]:
    """The one trace a run wrote, read back: its root's status, input and output."""
    [spans] = tracer.flushed
    [root] = [s for s in spans if not s.parent_span_id]
    return {
        "status": "ok" if root.status.code == Status.STATUS_CODE_OK else "error",
        "status_message": root.status.message or None,
        "input": json.loads(attribute(root, "input.value")),
        "output": json.loads(attribute(root, "output.value")),
    }


class _Run:
    """One analysis over a fake engine serving `rows` (a `FakeEngine` answering sure
    unless one is given), recorded by a `RecordingTracer`."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        engine_client: Any = None,
    ) -> None:
        self.engine = engine_client if engine_client is not None else FakeEngine(rows)
        self.tracer = RecordingTracer()
        # What `summary` reads, from the engine a test holds.
        self.engine.tracer = self.tracer
        self.analysis = OnboardingAnalysis(
            self.engine,
            TASK_ID,
            logger,
            tracer=self.tracer,
            now=lambda: NOW,
        )

    def request(self, **fields: Any) -> OnboardingAnalysisRequest:
        return OnboardingAnalysisRequest(**fields)

    def __call__(self, **fields: Any) -> OnboardingAnalysisResult:
        return self.analysis.run(self.request(**fields))


def _run(
    engine: Any,
    rows: list[dict[str, Any]] | None = None,
    **fields: Any,
) -> OnboardingAnalysisResult:
    run = _Run(rows if rows is not None else _rows(), engine_client=engine)
    run.analysis.logger = logging.getLogger("test-onboarding-run")
    return run(**fields)


def _report(result: OnboardingAnalysisResult) -> OnboardingReport:
    assert result.report is not None
    return result.report


def _by_kind(result: OnboardingAnalysisResult) -> dict[str, Any]:
    return {f.kind: f for f in _report(result).findings}


def _skipped(result: OnboardingAnalysisResult) -> list[tuple[str, str]]:
    return [(s.kind, s.reason) for s in _report(result).skipped]
