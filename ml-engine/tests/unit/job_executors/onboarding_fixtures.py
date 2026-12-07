"""Fixture traces and a fake GenAI Engine for the onboarding analysis tests.

Rows are shaped like the GenAI Engine's trace list, with trace-level aggregates taken
over every span, GUARDRAIL ones included, as the engine stores them. `ThreeStepEngine`
serves them on the three trace addresses the analysis reads (`onboarding_read`) and
answers each saved prompt with canned JSON, recording what it was sent.
"""

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from unittest.mock import MagicMock

from job_executors.onboarding_analysis_executor import (
    OnboardingAddress,
    OnboardingAnalysisExecutor,
    OnboardingAnalysisJobSpec,
    OnboardingAnalysisResult,
    OnboardingReport,
)
from job_executors.onboarding_engine_client import DefaultModel, PromptCompletion
from job_executors.onboarding_result import CATALOG_KEYS

NOW = datetime(2026, 11, 17, 12, 0, 0, tzinfo=timezone.utc)
TASK_ID = str(uuid.uuid4())

logger = logging.getLogger("test-onboarding-analysis-executor")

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
            )
        )
    return _trace(trace_id, spans, user_id=user, session_id=session)


def _rows(n: int = 24, **kwargs: Any) -> list[dict[str, Any]]:
    return [
        _support_trace(
            i % 20, f"user-{i % 6}", f"session-{i % 8}", failed=i % 7 == 0, **kwargs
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
                for key in CATALOG_KEYS
            ],
            "policies": [
                {"alias": "P1", "strength": "consider", "reason": "It handles people."},
            ],
        },
    )


def _ms(span: Mapping[str, Any]) -> float:
    return (
        datetime.fromisoformat(span["end_time"])
        - datetime.fromisoformat(span["start_time"])
    ).total_seconds() * 1000


class ThreeStepEngine:
    """Serves `rows` as the GenAI Engine's trace addresses would and answers the three
    saved prompts."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        answers: list[dict[str, Any]] | None = None,
        recommendation: str | None = None,
        asked: bool = True,
        model: DefaultModel | None = DefaultModel("anthropic", "claude"),
    ) -> None:
        self.rows = rows
        # Whether the light span rows carry an input (they do unless a test says not).
        self.asked_content = asked
        self.answers = list(answers if answers is not None else [SURE])
        self.recommendation = recommendation or _recommendation()
        self.model = model
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.summaries: list[dict[str, Any]] = []
        self.whole_read: list[str] = []
        self.asked: list[str] = []
        self.params: list[dict[str, Any]] = []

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
                    if any(s["status_code"] == params["status_code"] for s in r["spans"])
                ]
            if params.get("span_types"):
                newest = [
                    r
                    for r in newest
                    if any(s["span_kind"] == params["span_types"] for s in r["spans"])
                ]
            # The window: a trace whose start is in it.
            if params.get("start_time"):
                newest = [
                    r
                    for r in newest
                    if params["start_time"][:19] <= r["start_time"][:19]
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
                    "input_content": f"asked {s['span_name']}"
                    if self.asked_content
                    else None,
                }
                for r in newest
                for s in r["spans"]
            ]
            size = params["page_size"]
            return {"spans": spans[params["page"] * size : (params["page"] + 1) * size]}
        trace_id = path.rsplit("/", 1)[-1]
        self.whole_read.append(trace_id)
        [row] = [r for r in self.rows if r["trace_id"] == trace_id]
        return {"root_spans": row["spans"]}

    def run_prompt_variables(
        self, prompt_name: str, variables: Mapping[str, str]
    ) -> PromptCompletion:
        self.calls.append((prompt_name, dict(variables)))
        if prompt_name == "onboarding_recommendation":
            content = self.recommendation
        else:
            content = json.dumps(self.answers.pop(0))
        return PromptCompletion(content=content, cost_usd=0.01)

    def report_session(self, summary: dict[str, Any]) -> None:
        self.summaries.append(summary)

    def prompts(self) -> list[str]:
        return [name for name, _ in self.calls]


class _Run:
    """One executor over a fake GenAI Engine serving `rows` (a `ThreeStepEngine`
    answering sure unless one is given), with a recording uploader."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        engine_client: Any = None,
    ) -> None:
        self.engine = (
            engine_client if engine_client is not None else ThreeStepEngine(rows)
        )
        self.uploader = MagicMock()
        self.executor = OnboardingAnalysisExecutor(
            self.uploader,
            logger,
            now=lambda: NOW,
            engine_client=self.engine,
        )
        self.job_id = str(uuid.uuid4())

    def spec(self, **spec_fields: Any) -> OnboardingAnalysisJobSpec:
        return OnboardingAnalysisJobSpec(
            connector_id="connector-1",
            address=OnboardingAddress(task_id=TASK_ID),
            **spec_fields,
        )

    def __call__(self, **spec_fields: Any) -> OnboardingAnalysisResult:
        result = self.executor.execute(self.job_id, "run-1", self.spec(**spec_fields))
        self.uploader.upload.assert_called_once_with(self.job_id, "run-1", result)
        return result


def _run(
    engine: Any, rows: list[dict[str, Any]] | None = None, **spec: Any
) -> OnboardingAnalysisResult:
    run = _Run(rows if rows is not None else _rows(), engine_client=engine)
    run.executor.logger = logging.getLogger("test-onboarding-three-step")
    return run(**spec)


def _report(result: OnboardingAnalysisResult) -> OnboardingReport:
    assert result.report is not None
    return result.report


def _by_kind(result: OnboardingAnalysisResult) -> dict[str, Any]:
    return {f.kind: f for f in _report(result).findings}


def _skipped(result: OnboardingAnalysisResult) -> list[tuple[str, str]]:
    return [(s.kind, s.reason) for s in _report(result).skipped]
