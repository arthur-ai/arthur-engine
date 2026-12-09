"""The onboarding analysis over fixture traces: every trace counts, the outcomes, the
result's own rules, its trace in the system task, the progress lines, and the span
profile."""

import copy
import logging
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from schemas.onboarding_schemas import (
    OnboardingAnalysisResult,
    OnboardingOutcome,
    SampleSummary,
    SpanProfile,
    Totals,
)
from services.onboarding import analysis_service
from services.onboarding import report as onboarding_report
from services.onboarding.analysis_service import (
    CallFailed,
    Calls,
    OnboardingAnalysis,
    Progress,
    PromptCompletion,
    PromptRejected,
    heartbeat_line,
)
from services.onboarding.report import (
    NO_LLM_SPANS,
    NO_RETRIEVAL_SPANS,
    NO_TOOL_SPANS,
    ThreeStepRead,
    lookup_caps,
    lookup_tools,
    mark_relied_on,
    mark_retrievers,
    read_line,
    span_gaps,
)
from services.onboarding.result import PLAN_LINE, shown
from services.trace.internal_trace_service import InternalTraceService
from tests.unit.services.onboarding.analysis_fixtures import (
    NOW,
    POLICIES,
    TASK_ID,
    ThreeStepEngine,
    _agent_trace,
    _by_kind,
    _days_ago,
    _report,
    _rows,
    _Run,
    _run,
    _span,
    _trace,
    _validate_only_trace,
    logger,
)
from tests.unit.services.onboarding.analysis_fixtures import summary as trace_summary
from utils.constants import ARTHUR_SYSTEM_TASK_ID

pytestmark = pytest.mark.unit_tests

GUARDRAIL_SPAN_NAMES = ["guardrail.validate_prompt", "guardrail.validate_response"]
AGENT_SPAN_NAMES = ["ChatOpenAI", "lookup_order", "support_agent"]


def _no_model(rows: list[dict[str, Any]]) -> ThreeStepEngine:
    """An engine that serves `rows` but has no default model."""
    return ThreeStepEngine(rows, model=None)


# --- Every trace counts ------------------------------------------------------------------


def test_validate_only_traces_proceed_past_the_minimum() -> None:
    # A validate-only agent: each validate call is a trace of its own, GUARDRAIL spans only.
    run = _Run([_validate_only_trace(_days_ago(i)) for i in range(15)])

    report = _report(run(min_traces=10))

    assert report.calls_validate is True
    assert report.span_names == GUARDRAIL_SPAN_NAMES
    assert report.totals.traces == 15
    assert report.sample is not None and report.sample.traces == 15


def test_a_mixed_trace_keeps_every_span_with_its_kind() -> None:
    rows = []
    for i in range(3):
        trace_id = uuid.uuid4().hex
        start = _days_ago(i + 1)
        root = _span(trace_id, "support_agent", "AGENT", start, seconds=2)
        llm = _span(trace_id, "ChatOpenAI", "LLM", start, parent=root["span_id"])
        # Validate called with this trace's traceparent.
        guardrail = _span(
            trace_id,
            "guardrail.validate_prompt",
            "GUARDRAIL",
            start,
            seconds=10,
            parent=root["span_id"],
        )
        rows.append(_trace(trace_id, [root, llm, guardrail]))

    report = _report(_Run(rows)(min_traces=1))

    # Every span is profiled, and its kind tells a GUARDRAIL span apart.
    assert {s.name: s.kind for s in report.spans} == {
        "support_agent": "AGENT",
        "ChatOpenAI": "LLM",
        "guardrail.validate_prompt": "GUARDRAIL",
    }
    assert report.calls_validate is True
    # The trace-level columns are the engine's, over every span.
    assert report.totals.p95_latency_ms == pytest.approx(10000.0)


def test_a_span_with_no_kind_is_kept() -> None:
    rows = []
    for i in range(10):
        trace_id = uuid.uuid4().hex
        rows.append(
            _trace(trace_id, [_span(trace_id, "handle_request", None, _days_ago(i))])
        )

    report = _report(_Run(rows)(min_traces=10))

    assert report.span_names == ["handle_request"]
    assert [(s.name, s.kind) for s in report.spans] == [("handle_request", "UNKNOWN")]
    assert report.calls_validate is False
    assert report.sample is not None and report.sample.traces == 10


# --- Outcomes ----------------------------------------------------------------------------


def test_too_few_traces_ends_insufficient_traces_with_the_span_names_seen() -> None:
    rows = [_validate_only_trace(_days_ago(i)) for i in range(4)]
    rows += [_agent_trace(_days_ago(i)) for i in range(3)]
    run = _Run(rows)

    result = run(min_traces=10)

    assert result.outcome == OnboardingOutcome.INSUFFICIENT_TRACES
    report = _report(result)
    assert report.totals.traces == 7
    assert report.span_names == sorted(AGENT_SPAN_NAMES + GUARDRAIL_SPAN_NAMES)
    assert report.sample is None
    assert run.engine.calls == []


def test_completed_counts_every_trace() -> None:
    rows = [_validate_only_trace(_days_ago(i % 30)) for i in range(30)]
    rows += [
        _agent_trace(
            _days_ago(i),
            user=f"user-{i % 4}",
            session=f"session-{i % 8}",
            failed=i % 5 == 0,
        )
        for i in range(20)
    ]
    run = _Run(rows)

    result = run()

    assert result.outcome == OnboardingOutcome.COMPLETED
    report = _report(result)
    assert report.calls_validate is True
    assert report.span_names == sorted(AGENT_SPAN_NAMES + GUARDRAIL_SPAN_NAMES)
    totals = report.totals
    assert totals.traces == 50
    # The validate-only fixtures carry no user or session.
    assert totals.sessions == 8
    assert totals.end_users == 4
    assert totals.error_rate == pytest.approx(4 / 50)
    # 30 traces at 1.2 s and 20 at 4 s: the 95th percentile falls among the 4 s ones.
    assert totals.p95_latency_ms == pytest.approx(4000.0)
    assert totals.token_cost == pytest.approx(20 * 0.02)
    assert sum(day.traces for day in totals.traces_per_day) == 50
    assert len(totals.traces_per_hour_avg) == 24
    assert sum(h.traces for h in totals.traces_per_hour_avg) == pytest.approx(50 / 30)
    assert totals.quietest_hour_utc == 0
    assert report.sample is not None and report.sample.traces == 50


def test_no_default_model_gives_no_findings_and_asks_for_one() -> None:
    rows = _rows()
    engine = _no_model(rows)

    report = _report(_Run(rows, engine_client=engine)())

    assert report.findings == []
    assert [(s.kind, s.reason) for s in report.skipped] == [
        ("analysis_needs_model", "Set a default model to analyse this agent's traces."),
    ]
    assert engine.calls == [] and engine.whole_read == []


def test_an_engine_whose_default_model_cannot_be_read_could_not_run() -> None:
    rows = _rows()
    engine = ThreeStepEngine(rows)
    engine.default_model = MagicMock(side_effect=ConnectionError())  # type: ignore[method-assign]

    report = _report(_Run(rows, engine_client=engine)())

    assert report.findings == []
    assert [s.kind for s in report.skipped] == ["analysis_could_not_run"]


def test_a_required_call_is_retried_once_then_the_analysis_could_not_run() -> None:
    rows = _rows()
    engine = ThreeStepEngine(rows)
    engine.run_prompt_variables = MagicMock(side_effect=ConnectionError("down"))  # type: ignore[method-assign]

    report = _report(_Run(rows, engine_client=engine)())

    assert engine.run_prompt_variables.call_count == 2
    assert report.findings == []
    assert [s.kind for s in report.skipped] == ["analysis_could_not_run"]


def test_the_read_names_the_task_and_window() -> None:
    run = _Run([])

    result = run()

    assert result.outcome == OnboardingOutcome.INSUFFICIENT_TRACES
    report = _report(result)
    assert report.totals.traces == 0
    assert report.totals.quietest_hour_utc is None
    first = run.engine.params[0]
    assert run.engine.asked[0] == "/api/v1/traces"
    assert first["task_ids"] == TASK_ID
    assert first["start_time"][:19] == (NOW - timedelta(days=30)).isoformat()[:19]
    assert first["end_time"][:19] == NOW.isoformat()[:19]
    # The window asked for held nothing, nor did the wider ones: the widest is said.
    assert report.window.end == NOW
    assert report.window.start == NOW - timedelta(days=365)


# --- The result and its upload -----------------------------------------------------------


def test_the_result_refuses_undeclared_fields() -> None:
    # As the Platform's model does: an undeclared field could carry trace content.
    with pytest.raises(ValidationError):
        SampleSummary(traces=1, trace_ids=["t1"])  # type: ignore[call-arg]


def test_the_result_matches_its_outcome() -> None:
    with pytest.raises(ValidationError):
        OnboardingAnalysisResult(outcome=OnboardingOutcome.COMPLETED)
    with pytest.raises(ValidationError):
        OnboardingAnalysisResult(outcome=OnboardingOutcome.FAILED)


def test_span_names_stay_within_the_platform_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(onboarding_report, "MAX_SPAN_NAMES", 2)
    too_long = "x" * (onboarding_report.MAX_SPAN_NAME_LENGTH + 1)
    rows = []
    for i in range(10):
        trace_id = uuid.uuid4().hex
        spans = [_span(trace_id, "frequent", "CHAIN", _days_ago(i))]
        spans.append(_span(trace_id, too_long, "CHAIN", _days_ago(i)))
        if i < 5:
            spans.append(_span(trace_id, "common", "CHAIN", _days_ago(i)))
        if i == 0:
            spans.append(_span(trace_id, "aaa_rare", "CHAIN", _days_ago(i)))
        rows.append(_trace(trace_id, spans))

    report = _report(_Run(rows)(min_traces=1))

    # The most frequent names that fit, never one the Platform would refuse.
    assert report.span_names == ["common", "frequent"]


def test_the_analysis_records_its_steps_and_result_in_its_trace() -> None:
    rows = [_agent_trace(_days_ago(i)) for i in range(12)]
    engine = _no_model(rows)

    result = _Run(rows, engine_client=engine)()

    summary = trace_summary(engine.tracer)
    assert summary["status"] == "ok"
    assert [s["name"] for s in summary["steps"]] == ["read"]
    assert summary["steps"][0]["attributes"]["traces"] == 12
    assert summary["input"] == {
        "agent_task_id": TASK_ID,
        "connector_id": "connector-1",
        "sample_size": 500,
    }
    assert summary["output"]["outcome"] == result.outcome.value == "completed"
    assert summary["output"]["traces_read"] == 12
    assert summary["output"]["skipped"] == [
        "analysis_needs_model: Set a default model to analyse this agent's traces."
    ]
    # Counts and verdicts only: nothing read from the traces.
    assert set(summary["output"]) == {
        "outcome",
        "traces_read",
        "findings",
        "skipped",
        "llm_calls",
        "cost_usd",
    }


def test_the_analysis_trace_keeps_each_findings_verdict() -> None:
    rows = _rows()
    engine = ThreeStepEngine(rows)

    _run(engine, rows, policies=POLICIES)

    summary = trace_summary(engine.tracer)
    findings = summary["output"]["findings"]
    assert findings["guardrail.pii"] == "yes"
    # Unavailable on these spans: not recommended, whatever the model said.
    assert findings["eval.groundedness"] == "no"
    assert findings["policy.match.P1"] == "yes"
    # The profile gives no verdict.
    assert "profile" not in findings
    assert summary["output"]["llm_calls"] == 2


def test_progress_lines_are_plain_words_with_no_trace_counts_but_the_read_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = _rows(n=31)
    caplog.set_level(logging.DEBUG)

    _run(ThreeStepEngine(rows), rows, policies=POLICIES)

    lines = [
        r.getMessage()
        for r in caplog.records
        if r.name == "test-onboarding-three-step" and r.levelno >= logging.INFO
    ]
    assert lines[0] == PLAN_LINE
    assert "Reading a few of them in full to work out what your agent does." in lines
    assert "Working out what your agent does." in lines
    assert "Matching your policies." in lines
    assert "Done." in lines
    # Once every trace is counted, the read line states the totals.
    read = [line for line in lines if line.startswith("Found ")]
    assert read == [
        "Found 31 traces from the last 30 days (8 sessions, 6 users); "
        "looking closely at all of them."
    ], lines
    for line in lines:
        if line not in read:
            assert not re.search(r"\b31\b", line), line


def test_progress_lines_are_impersonal() -> None:
    assert PLAN_LINE == (
        "Finding your agent's recent traces, working out what it does from a few of "
        "them, then matching Arthur's checks and your policies."
    )
    assert not re.search(r"\bI('ll|'m)?\b", PLAN_LINE)


def test_at_most_twenty_policies_are_offered() -> None:
    many = [
        {**POLICIES[0], "alias": f"P{i}", "name": f"Policy {i}"} for i in range(1, 26)
    ]
    rows = _rows()
    engine = ThreeStepEngine(rows)

    _run(engine, rows, policies=many)

    [sent] = [v for n, v in engine.calls if n == "onboarding_recommendation"]
    assert "P20 " in sent["policies"] and "P21 " not in sent["policies"]


def test_the_tasks_enabled_engine_rules_are_already_in_place() -> None:
    rows = _rows()

    class WithRules(ThreeStepEngine):
        def task_rules(self, task_id: str) -> list[dict[str, Any]]:
            return [
                {"type": "PIIDataRule", "enabled": True},
                {"type": "PromptInjectionRule", "enabled": True},
                {"type": "ToxicityRule", "enabled": False},
            ]

    findings = _by_kind(_run(WithRules(rows), rows))

    for key in ("guardrail.pii", "guardrail.prompt_injection"):
        assert findings[key].title.endswith("already in place")
        assert findings[key].values["strength"] == 0.0
        # No trace records a guardrail span: the rule runs on every trace read.
        assert findings[key].values["traces_matched"] == 24.0
        assert findings[key].detail == "Already configured on this agent in Arthur."
    # A disabled rule is not running.
    assert not findings["guardrail.toxicity"].title.endswith("already in place")


def test_a_run_reports_no_policy_finding_but_the_organizations_own() -> None:
    rows = _rows()

    kinds = set(_by_kind(_run(ThreeStepEngine(rows), rows, policies=POLICIES)))

    # A policy finding is only ever a match to one of the organization's policies:
    # no template, no baseline.
    assert "policy.match.P1" in kinds
    assert {
        k
        for k in kinds
        if k.startswith("policy.") and not k.startswith("policy.match.")
    } == set()


# --- The span profile --------------------------------------------------------------------


def test_the_report_profiles_each_span_name_by_kind_and_place() -> None:
    # What Create wires transforms to: the first LLM span reads what the user asked, the
    # last what the agent answered.
    def trace(start: datetime, with_tool: bool) -> dict[str, Any]:
        trace_id = uuid.uuid4().hex
        root = _span(trace_id, "support_agent", "AGENT", start, seconds=5)
        spans = [
            root,
            _span(trace_id, "plan", "LLM", start + timedelta(seconds=1)),
            _span(trace_id, "respond", "LLM", start + timedelta(seconds=4)),
        ]
        if with_tool:
            spans.append(
                _span(trace_id, "lookup_order", "TOOL", start + timedelta(seconds=2))
            )
        return _trace(trace_id, spans)

    rows = [trace(_days_ago(i), with_tool=i % 2 == 0) for i in range(20)]
    report = _report(_Run(rows)())

    spans = {s.name: s for s in report.spans}
    assert {name: s.kind for name, s in spans.items()} == {
        "support_agent": "AGENT",
        "plan": "LLM",
        "respond": "LLM",
        "lookup_order": "TOOL",
    }
    assert spans["support_agent"].position == 0
    assert spans["plan"].position == 1
    # Third in traces without the tool, fourth in those with it.
    assert spans["respond"].position == 2.5
    assert spans["lookup_order"].traces == 10 and spans["plan"].traces == 20
    # The most frequent names first.
    assert report.spans[-1].name == "lookup_order"


def test_a_trace_counts_once_for_a_name_its_spans_record_under_two_kinds() -> None:
    rows = []
    for i in range(6):
        trace_id = uuid.uuid4().hex
        start = _days_ago(i)
        rows.append(
            _trace(
                trace_id,
                [
                    _span(trace_id, "support_agent", "AGENT", start, seconds=4),
                    _span(trace_id, "operation", "CHAIN", start + timedelta(seconds=1)),
                    _span(trace_id, "operation", "TOOL", start + timedelta(seconds=2)),
                ],
            )
        )

    spans = {s.name: s for s in _report(_Run(rows)(min_traces=1)).spans}

    assert spans["operation"].traces == 6
    assert spans["support_agent"].traces == 6


def test_a_span_without_a_name_still_takes_its_place_in_the_trace() -> None:
    rows = []
    for i in range(6):
        trace_id = uuid.uuid4().hex
        start = _days_ago(i)
        unnamed = _span(trace_id, "x", "AGENT", start, seconds=4)
        unnamed["span_name"] = None
        rows.append(
            _trace(
                trace_id,
                [unnamed, _span(trace_id, "plan", "LLM", start + timedelta(seconds=1))],
            )
        )

    spans = {s.name: s for s in _report(_Run(rows)(min_traces=1)).spans}

    # The second span of its trace, as its position says.
    assert spans["plan"].position == 1


def _profile(
    name: str, kind: str, position: float = 0, traces: int = 10
) -> SpanProfile:
    return SpanProfile(name=name, kind=kind, position=position, traces=traces)


def test_a_retriever_is_reference_material_by_its_kind() -> None:
    spans = [
        _profile("plan", "LLM"),
        _profile("web_search", "TOOL"),
        _profile("policy_kb", "RETRIEVER"),
    ]

    mark_retrievers(spans)

    by_name = {s.name: s for s in spans}
    assert by_name["policy_kb"].reference
    assert not by_name["web_search"].reference and not by_name["plan"].reference
    # Nothing here tells where a tool's output comes from.
    assert not any(s.reaches_outside for s in spans)


def test_span_gaps_match_what_create_can_wire() -> None:
    chatbot = [_profile("ChatOpenAI", "LLM")]
    assert span_gaps(chatbot, calls_validate=False) == {
        "eval.groundedness": NO_RETRIEVAL_SPANS,
        "guardrail.hallucination": NO_RETRIEVAL_SPANS,
        "eval.tool_selection": NO_TOOL_SPANS,
    }
    # An agent that calls validate gets the hallucination guardrail as a rule, which
    # reads the context it sends, not spans.
    assert "guardrail.hallucination" not in span_gaps(chatbot, calls_validate=True)
    rag = [
        _profile("ChatOpenAI", "LLM"),
        _profile("search", "TOOL"),
        _profile("kb", "RETRIEVER"),
    ]
    mark_retrievers(rag)
    assert span_gaps(rag, calls_validate=False) == {}
    no_llm = span_gaps([_profile("job", "CHAIN")], calls_validate=False)
    assert no_llm["guardrail.pii"] == NO_LLM_SPANS
    assert no_llm["eval.goal_accuracy"] == NO_LLM_SPANS


def test_a_tool_span_the_answers_rely_on_is_a_look_up() -> None:
    spans = [
        _profile("plan", "LLM"),
        _profile("get_snow_report", "TOOL"),
        _profile("book_ski_lesson", "TOOL"),
        _profile("handbook", "RETRIEVER"),
        _profile("run_tool", "CHAIN"),
    ]
    mark_retrievers(spans)

    mark_relied_on(spans, {}, ["get_snow_report", "handbook", "run_tool"])

    # Reference material stays reference, and a step recorded as another kind is not
    # a look-up (a check reads TOOL spans).
    assert {s.name for s in spans if s.lookup} == {"get_snow_report"}
    # The flag is the analysis's own: the report's span does not carry it.
    assert "lookup" not in spans[1].model_dump()


def test_the_report_lists_the_look_up_tools_with_their_span() -> None:
    spans = [
        _profile("plan", "LLM"),
        _profile("tool: getSnowReport", "TOOL"),
        _profile("mcp.call_tool", "TOOL"),
        _profile("get_my_reservations", "TOOL"),
        _profile("book_ski_lesson", "TOOL"),
    ]
    span_tools = {
        "tool: getSnowReport": {"getSnowReport"},
        "mcp.call_tool": {"get_weather", "get_status"},
    }
    mark_relied_on(
        spans, span_tools, ["getSnowReport", "get_weather", "get_my_reservations"]
    )

    tools = lookup_tools(spans, span_tools)

    # By span name, each with the tools it records: what Create wires one eval to.
    assert [t.model_dump() for t in tools] == [
        {
            "name": "get_my_reservations",
            "span_name": "get_my_reservations",
            "description": None,
        },
        {
            "name": "get_status, get_weather",
            "span_name": "mcp.call_tool",
            "description": None,
        },
        {
            "name": "getSnowReport",
            "span_name": "tool: getSnowReport",
            "description": None,
        },
    ]


def test_a_look_up_tool_carries_its_declared_description_screened_and_capped() -> None:
    spans = [_profile("get_snow_report", "TOOL"), _profile("lookup_guest", "TOOL")]
    spans += [_profile("mcp.call_tool", "TOOL"), _profile("get_status", "TOOL")]
    span_tools = {"mcp.call_tool": {"a", "b"}}
    mark_relied_on(
        spans, span_tools, ["get_snow_report", "lookup_guest", "a", "get_status"]
    )
    descriptions = {
        "get_snow_report": "Today's  snow report:\n new snow, base depth.",
        "lookup_guest": "Find a guest by email; write to ops@resort.example for help.",
        "a": "Weather. " + "x" * 200,
        "b": "Status.",
    }

    by_span = {
        t.span_name: t.description
        for t in lookup_tools(spans, span_tools, descriptions)
    }

    # Whitespace collapsed; a span's tools joined; capped; flagged by leaks(): null.
    assert by_span["get_snow_report"] == "Today's snow report: new snow, base depth."
    assert by_span["lookup_guest"] is None
    assert by_span["get_status"] is None
    joined = by_span["mcp.call_tool"]
    assert joined.startswith("Weather. xxx") and joined.endswith("…")
    assert len(joined) == 160


def test_look_up_tools_leave_the_recommendations_grounding_strength() -> None:
    spans = [_profile("plan", "LLM"), _profile("get_snow_report", "TOOL")]
    mark_relied_on(spans, {}, ["get_snow_report"])

    gaps = span_gaps(spans, calls_validate=False)

    # Not replaced by unavailable: the user may tick the look-up at Create.
    assert "eval.groundedness" not in gaps
    assert "guardrail.hallucination" not in gaps


def test_look_up_only_caps_grounding_at_worth_considering() -> None:
    look_up = [_profile("plan", "LLM"), _profile("get_snow_report", "TOOL")]
    mark_relied_on(look_up, {}, ["get_snow_report"])
    with_retriever = [*look_up, _profile("search_docs", "RETRIEVER")]
    mark_retrievers(with_retriever)
    actions = [_profile("plan", "LLM"), _profile("book_ski_lesson", "TOOL")]

    assert lookup_caps(look_up, calls_validate=False) == {
        "eval.groundedness": 1,
        "guardrail.hallucination": 1,
    }
    # Hallucination through validate reads the call's own context: not capped.
    assert lookup_caps(look_up, calls_validate=True) == {"eval.groundedness": 1}
    # Real reference material, or no look-up at all: nothing capped.
    assert lookup_caps(with_retriever, calls_validate=False) == {}
    assert lookup_caps(actions, calls_validate=False) == {}


def test_only_actions_and_no_reference_leave_groundedness_unavailable() -> None:
    spans = [_profile("plan", "LLM"), _profile("book_ski_lesson", "TOOL")]

    gaps = span_gaps(spans, calls_validate=False)

    assert gaps["eval.groundedness"] == NO_RETRIEVAL_SPANS
    assert gaps["guardrail.hallucination"] == NO_RETRIEVAL_SPANS
    assert lookup_tools(spans, {}) == []


def _light_read(rows: list[dict[str, Any]]) -> ThreeStepRead:
    return ThreeStepRead.of(
        ThreeStepEngine(rows).get,
        TASK_ID,
        _days_ago(30),
        NOW,
        eval_paths=["attributes.input.value", "attributes.output.value"],
    )


def _old_trace_with(*extra: tuple[str, str | None, dict[str, Any]]) -> list[Any]:
    """An old trace's spans as the model reads them whole: the agent's own steps, then
    each (name, kind, attributes) of `extra`."""
    row = _agent_trace(_days_ago(25))
    spans = list(row["spans"])
    for i, (name, kind, attributes) in enumerate(extra):
        start = _days_ago(25) + timedelta(seconds=3 + i)
        span = _span(row["trace_id"], name, kind, start)
        span["raw_data"]["attributes"] = attributes
        spans.append(span)
    return spans


def test_a_tool_only_the_traces_read_show_is_a_look_up_the_checks_can_read() -> None:
    read = _light_read([_agent_trace(_days_ago(i / 4)) for i in range(6)])
    # Only a trace the model read holds the agent's knowledge base: under its own name
    # in one, and as a generic step naming its tool in another.
    whole = [
        _old_trace_with(("policy_kb", "TOOL", {})),
        _old_trace_with(("run_tool", None, {"tool": {"name": "policy_kb"}})),
    ]
    before = span_gaps(read.spans, calls_validate=False)
    assert before["eval.groundedness"] == NO_RETRIEVAL_SPANS
    assert before["guardrail.hallucination"] == NO_RETRIEVAL_SPANS

    read.add_model_calls(whole)
    read.add_read_lookups(whole)
    mark_relied_on(read.spans, read.span_tools, ["policy_kb"])

    by_name = {s.name: s for s in read.spans}
    assert by_name["policy_kb"].lookup and by_name["run_tool"].lookup
    assert (by_name["policy_kb"].traces, by_name["policy_kb"].position) == (1, 3)
    assert read.span_tools["run_tool"] == {"policy_kb"}
    assert {"policy_kb", "run_tool"} <= set(read.span_names)
    # Counted on the traces the model chose, so no path counts: nothing falls short.
    assert by_name["policy_kb"].paths is None
    # The two grounding checks are no longer unavailable, and no other item changes.
    assert {
        k: v
        for k, v in before.items()
        if k not in {"eval.groundedness", "guardrail.hallucination"}
    } == span_gaps(read.spans, calls_validate=False)
    # As for any agent whose only reference material is look-up tools.
    assert lookup_caps(read.spans, calls_validate=False) == {
        "eval.groundedness": 1,
        "guardrail.hallucination": 1,
    }
    assert [t.name for t in lookup_tools(read.spans, read.span_tools)] == [
        "policy_kb",
        "policy_kb",
    ]


def test_only_tools_and_retrievers_are_added_from_the_traces_read() -> None:
    read = _light_read([_agent_trace(_days_ago(i / 4)) for i in range(6)])
    whole = [
        _old_trace_with(
            ("rerank_answer", "LLM", {}),
            ("step", "LLM", {}),
            ("step", "LLM", {}),
            ("step", "TOOL", {}),
            ("tool_call summarise", "CHAIN", {"llm": {"model_name": "gpt-4o"}}),
            ("handbook", "RETRIEVER", {}),
            ("plan_step", "CHAIN", {}),
            ("mcp__0123abcd-0123-4567-89ab-0123456789ab__read", "TOOL", {}),
        ),
    ]

    read.add_model_calls(whole)
    read.add_read_lookups(whole)

    added = {s.name for s in read.spans} - set(AGENT_SPAN_NAMES)
    # A model call seen only there, of any kind and even one naming a tool, would move
    # the first or last model call the checks read; a name the Platform is not sent as
    # is matches nothing.
    assert added == {"handbook"}
    assert next(s for s in read.spans if s.name == "handbook").reference


def test_a_name_the_light_rows_profile_keeps_its_profile() -> None:
    read = _light_read([_agent_trace(_days_ago(i / 4)) for i in range(6)])
    before = [s.model_copy(deep=True) for s in read.spans]
    tools = {k: set(v) for k, v in read.span_tools.items()}
    # The same names, at other places, with a tool name the rows never gave.
    whole = [
        [
            {**s, "span_kind": "TOOL", "raw_data": {"attributes": {"tool.name": "x"}}}
            for s in reversed(_old_trace_with())
        ],
    ]

    read.add_read_lookups(whole)

    assert read.spans == before
    assert read.span_tools == tools


def test_nothing_read_leaves_the_read_as_it_was() -> None:
    read = _light_read([_agent_trace(_days_ago(i / 4)) for i in range(6)])
    before = copy.deepcopy(read)

    read.add_read_lookups([])

    assert read == before


# --- Progress ----------------------------------------------------------------------------


def test_a_long_wait_repeats_the_last_line_marked_a_short_one_says_nothing() -> None:
    said: list[str] = []
    # Released once per line, so the test waits for the worker, not for the scheduler.
    heard = threading.Semaphore(0)

    def hear(line: str) -> None:
        said.append(line)
        heard.release()

    job_logger = MagicMock()
    job_logger.info.side_effect = lambda line, **_: hear(line)
    now = [0.0]
    progress = Progress(
        job_logger,
        every=0.05,
        clock=lambda: now[0],
    )
    progress.say("Matching Arthur's checks.")

    with progress.waiting():
        pass
    assert said == ["Matching Arthur's checks."]

    assert heard.acquire(timeout=5)  # the line said above
    with progress.waiting():
        now[0] = 8.0
        assert heard.acquire(timeout=5)
        now[0] = 16.0
        assert heard.acquire(timeout=5)
    assert said == [
        "Matching Arthur's checks.",
        "Matching Arthur's checks. (still working, 0:08)",
        "Matching Arthur's checks. (still working, 0:16)",
    ]


def test_a_line_equal_to_the_last_one_said_is_not_said_again() -> None:
    said: list[str] = []
    job_logger = MagicMock()
    job_logger.info.side_effect = lambda line, **_: said.append(line)
    progress = Progress(job_logger)

    for line in [
        "About a third.",
        "About a third.",
        "About halfway.",
        "About a third.",
    ]:
        progress.say(line)

    assert said == ["About a third.", "About halfway.", "About a third."]


def test_a_heartbeat_never_lands_after_a_newer_line() -> None:
    said: list[str] = []
    now = [0.0]
    job_logger = MagicMock()
    progress = Progress(job_logger, clock=lambda: now[0])
    progress.say("Reading your traces.")
    now[0] = 8.0
    newer = threading.Thread(target=progress.say, args=("Matching Arthur's checks.",))

    def info(line: str, **_: Any) -> None:
        if "still working" in line:
            # The next stage is said while this heartbeat is on its way to the log.
            newer.start()
            newer.join(0.3)
        said.append(line)

    job_logger.info.side_effect = info
    progress._beat()
    newer.join(5)

    # The wizard shows the last line logged: the newer stage, not the old one's beat.
    assert said == [
        "Reading your traces. (still working, 0:08)",
        "Matching Arthur's checks.",
    ]


def test_a_heartbeat_counts_from_when_its_line_was_said() -> None:
    assert (
        heartbeat_line("Matching your policies.", 75.9)
        == "Matching your policies. (still working, 1:15)"
    )


def test_a_slow_read_keeps_the_job_talking_and_never_logs_a_line_twice_in_a_row(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = [_agent_trace(_days_ago(i / 4)) for i in range(12)]
    run = _Run(rows)
    serve = run.engine.get

    def slow(path: str, params: Any) -> Any:
        time.sleep(0.06)
        return serve(path, params)

    run.engine.get = slow  # type: ignore[method-assign]
    real_progress = Progress
    monkeypatch.setattr(
        analysis_service,
        "Progress",
        lambda logger: real_progress(logger, every=0.02),
    )
    caplog.set_level(logging.INFO, logger=logger.name)

    run(min_traces=1)

    lines = [r.getMessage() for r in caplog.records if r.name == logger.name]
    beats = [line for line in lines if "(still working, " in line]
    assert beats, lines
    for before, after in zip(lines, lines[1:]):
        assert before != after, lines
    # Each heartbeat repeats a line already said, marked.
    plain = [line for line in lines if line not in beats]
    for beat in beats:
        assert beat.rsplit(" (still working, ", 1)[0] in plain, beat


def _window_totals(traces: int, sessions: int, end_users: int) -> Any:
    return Totals(
        traces=traces,
        sessions=sessions,
        end_users=end_users,
        error_rate=None,
        p95_latency_ms=None,
        token_cost=None,
        traces_per_day=[],
        traces_per_hour_avg=[],
        quietest_hour_utc=None,
    )


def test_the_read_line_says_how_many_were_found_and_how_many_looked_at_closely() -> (
    None
):
    assert read_line(_window_totals(3520, 361, 284), 30, 500) == (
        "Found 3,520 traces from the last 30 days (361 sessions, 284 users); "
        "looking closely at the newest 500."
    )
    assert read_line(_window_totals(1, 1, 1), 30, 1) == (
        "Found 1 trace from the last 30 days (1 session, 1 user); looking closely at it."
    )
    # Traces with no session or user ids have none to count.
    assert read_line(_window_totals(12, 0, 0), 90, 12) == (
        "Found 12 traces from the last 90 days; looking closely at all of them."
    )
    assert read_line(_window_totals(0, 0, 0), 365, 0) == (
        "Found no traces from the last 365 days."
    )


def test_a_busy_agents_read_line_says_only_the_newest_were_looked_at_closely(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(onboarding_report, "THREE_STEP_TRACES", 5)
    caplog.set_level(logging.INFO, logger=logger.name)

    _Run([_agent_trace(_days_ago(i / 4)) for i in range(12)])(min_traces=1)

    lines = [r.getMessage() for r in caplog.records if r.name == logger.name]
    assert (
        "Found 12 traces from the last 30 days (1 session, 1 user); "
        "looking closely at the newest 5."
    ) in lines


def test_a_trace_that_cannot_be_written_does_not_fail_the_analysis() -> None:
    rows = [_agent_trace(_days_ago(i)) for i in range(12)]
    session = MagicMock()
    session.commit.side_effect = ConnectionError()
    tracer = InternalTraceService(
        session,
        task_id=ARTHUR_SYSTEM_TASK_ID,
        service_name="test onboarding analysis",
    )

    result = OnboardingAnalysis(
        _no_model(rows),
        TASK_ID,
        logger,
        tracer=tracer,
        now=lambda: NOW,
    ).run(_Run(rows).request())

    assert result.outcome == OnboardingOutcome.COMPLETED


# --- Model calls -------------------------------------------------------------------------


def test_a_refused_call_is_not_retried() -> None:
    engine = MagicMock()
    engine.run_prompt_variables.side_effect = PromptRejected(400)

    with pytest.raises(CallFailed):
        Calls(engine).run("onboarding_understand", {})

    assert engine.run_prompt_variables.call_count == 1


def test_a_zero_model_call_limit_still_lets_a_call_through() -> None:
    code = (
        "from services.onboarding import analysis_service as s;"
        "print(s._MODEL_CALLS.acquire(timeout=1))"
    )
    env = {
        **os.environ,
        "ONBOARDING_MAX_MODEL_CALLS": "0",
        "PYTHONPATH": os.pathsep.join(sys.path),
    }

    out = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert out.stdout.strip().endswith("True"), out.stderr[-500:]


def test_model_calls_in_flight_are_capped_across_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        analysis_service,
        "_MODEL_CALLS",
        threading.BoundedSemaphore(2),
    )
    lock, now, most = threading.Lock(), [0], [0]
    # Two calls are held in flight until both have entered; a third may not enter
    # until they are let go.
    both_in, release = threading.Barrier(2), threading.Event()

    class Held:
        def run_prompt_variables(self, prompt: str, variables: Any) -> Any:
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            try:
                both_in.wait(timeout=5)
            except threading.BrokenBarrierError:
                pass
            assert release.wait(timeout=5)
            with lock:
                now[0] -= 1
            return PromptCompletion(content="{}", cost_usd=0.0)

    calls = Calls(Held(), attempts=1)  # type: ignore[arg-type]
    threads = [threading.Thread(target=calls.run, args=("p", {})) for _ in range(8)]
    for t in threads:
        t.start()
    for _ in range(50):
        if most[0] == 2:
            break
        threading.Event().wait(0.02)
    in_flight = now[0]
    release.set()
    for t in threads:
        t.join(timeout=5)

    assert in_flight == 2
    assert calls.calls == 8 and most[0] == 2


def test_a_shown_reason_drops_fact_ids_and_internal_labels_anywhere() -> None:
    assert shown(
        "The agent faces customers directly, so user text could try to take over its "
        "instructions even though no tool output comes from outside "
        "(audience=customers, F16, F17)."
    ) == (
        "The agent faces customers directly, so user text could try to take over its "
        "instructions even though no tool output comes from outside."
    )
    assert shown(
        "Tools touch people's records (F3, data_kinds=personal_contact) often."
    ) == ("Tools touch people's records often.")
    assert shown("Retrieval is present (F7).") == "Retrieval is present."
    for leftover in ("(profile audience,)", "(,)", "()", ",)", "(,"):
        assert leftover not in shown(
            "Customers type to it (profile audience, F2), and (F3, F4) it acts (F5, )."
        )
