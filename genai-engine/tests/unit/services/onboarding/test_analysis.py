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
import uuid
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from arthur_common.models.llm_model_providers import ModelProvider
from pydantic import ValidationError

from schemas.onboarding_schemas import (
    OnboardingAnalysisResult,
    OnboardingOutcome,
    SampleSummary,
    SpanPath,
    SpanProfile,
    Totals,
)
from services.onboarding import analysis_service
from services.onboarding import read as onboarding_read
from services.onboarding import report as onboarding_report
from services.onboarding.analysis_explore import EXPLORE_ATTEMPTS
from services.onboarding.analysis_service import (
    CallFailed,
    Calls,
    OnboardingAnalysis,
    Progress,
    PromptCompletion,
    PromptRejected,
)
from services.onboarding.report import (
    NO_LLM_SPANS,
    NO_READABLE_TOOL_CHOICE,
    NO_RETRIEVAL_SPANS,
    NO_TOOL_SPANS,
    TraceRead,
    lookup_caps,
    lookup_tools,
    mark_relied_on,
    mark_retrievers,
    read_line,
    span_gaps,
)
from services.onboarding.result import PLAN_LINE, is_model_call, public_span_name, shown
from services.trace.internal_trace_service import InternalTraceService
from tests.unit.services.onboarding.analysis_fixtures import (
    NOW,
    POLICIES,
    TASK_ID,
    FakeEngine,
    _agent_trace,
    _by_kind,
    _days_ago,
    _report,
    _rows,
    _Run,
    _run,
    _span,
    _support_trace,
    _trace,
    _validate_only_trace,
    logger,
    shipped_agent_prompt,
)
from tests.unit.services.onboarding.analysis_fixtures import summary as trace_summary
from utils.constants import ARTHUR_SYSTEM_TASK_ID

pytestmark = pytest.mark.unit_tests

GUARDRAIL_SPAN_NAMES = ["guardrail.validate_prompt", "guardrail.validate_response"]
AGENT_SPAN_NAMES = ["ChatOpenAI", "lookup_order", "support_agent"]


def _no_model(rows: list[dict[str, Any]]) -> FakeEngine:
    """An engine that serves `rows` but has no default model."""
    return FakeEngine(rows, model=None)


# --- Every trace counts ------------------------------------------------------------------


def test_validate_only_traces_are_analysed() -> None:
    # A validate-only agent: each validate call is a trace of its own, GUARDRAIL spans only.
    run = _Run([_validate_only_trace(_days_ago(i)) for i in range(15)])

    report = _report(run())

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

    report = _report(_Run(rows)())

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

    report = _report(_Run(rows)())

    assert report.span_names == ["handle_request"]
    assert [(s.name, s.kind) for s in report.spans] == [("handle_request", "UNKNOWN")]
    assert report.calls_validate is False
    assert report.sample is not None and report.sample.traces == 10


# --- Outcomes ----------------------------------------------------------------------------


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
    assert engine.sent == [] and engine.whole_read == []


def test_a_saved_prompt_that_names_its_model_runs_without_a_default_model() -> None:
    rows = _rows()
    engine = _no_model(rows)
    engine.saved_prompt = shipped_agent_prompt(
        model_provider=ModelProvider.ANTHROPIC,
        model_name="claude-sonnet-4-5",
    )

    report = _report(_Run(rows, engine_client=engine)())

    assert report.findings
    assert "analysis_needs_model" not in [s.kind for s in report.skipped]
    assert engine.sent


def test_an_engine_whose_default_model_cannot_be_read_could_not_run() -> None:
    rows = _rows()
    engine = FakeEngine(rows)
    engine.default_model = MagicMock(side_effect=ConnectionError())  # type: ignore[method-assign]

    report = _report(_Run(rows, engine_client=engine)())

    assert report.findings == []
    assert [s.kind for s in report.skipped] == ["analysis_could_not_run"]


def test_a_saved_prompt_that_names_its_model_runs_when_the_default_cannot_be_read() -> (
    None
):
    rows = _rows()
    engine = FakeEngine(rows)
    engine.saved_prompt = shipped_agent_prompt(
        model_provider=ModelProvider.ANTHROPIC,
        model_name="claude-sonnet-4-5",
    )
    engine.default_model = MagicMock(side_effect=ConnectionError())  # type: ignore[method-assign]

    report = _report(_Run(rows, engine_client=engine)())

    assert report.findings
    assert "analysis_could_not_run" not in [s.kind for s in report.skipped]
    assert engine.sent


def test_a_default_model_that_cannot_be_read_again_keeps_the_usual_sizes() -> None:
    rows = _rows()
    engine = FakeEngine(rows)
    # Read once to see the analysis can run, then not again for the context window.
    engine.default_model = MagicMock(  # type: ignore[method-assign]
        side_effect=[engine.model, ConnectionError()],
    )

    report = _report(_Run(rows, engine_client=engine)())

    assert engine.default_model.call_count == 2
    assert report.findings
    assert "analysis_could_not_run" not in [s.kind for s in report.skipped]


def test_a_failing_model_call_is_retried_then_the_analysis_could_not_run() -> None:
    rows = _rows()
    engine = FakeEngine(rows)
    engine.run_tools = MagicMock(  # type: ignore[method-assign]
        side_effect=ConnectionError("down"),
    )

    report = _report(_Run(rows, engine_client=engine)())

    assert engine.run_tools.call_count == EXPLORE_ATTEMPTS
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

    report = _report(_Run(rows)())

    # The most frequent names that fit, never one the Platform would refuse.
    assert report.span_names == ["common", "frequent"]


def test_the_analysis_records_its_steps_and_result_in_its_trace() -> None:
    rows = [_agent_trace(_days_ago(i)) for i in range(12)]
    engine = _no_model(rows)

    result = _Run(rows, engine_client=engine)()

    summary = trace_summary(engine.tracer)
    assert summary["status"] == "ok"
    # The read's counts are on the root itself, not on a span of their own.
    assert summary["output"]["read"]["traces"] == 12
    assert summary["input"] == {"agent_task_id": TASK_ID}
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
        "read",
    }


def test_the_analysis_trace_keeps_each_findings_verdict() -> None:
    rows = _rows()
    engine = FakeEngine(rows)

    _run(engine, rows, policies=POLICIES)

    summary = trace_summary(engine.tracer)
    findings = summary["output"]["findings"]
    assert findings["guardrail.pii"] == "yes"
    # Unavailable on these spans: not recommended, whatever the model said.
    assert findings["eval.groundedness"] == "no"
    assert findings["policy.match.P1"] == "yes"
    # The profile gives no verdict.
    assert "profile" not in findings
    assert summary["output"]["llm_calls"] == 1


def test_progress_lines_are_plain_words_with_no_trace_counts_but_the_read_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = _rows(n=31)
    caplog.set_level(logging.DEBUG)

    _run(FakeEngine(rows), rows, policies=POLICIES)

    lines = [
        r.getMessage()
        for r in caplog.records
        if r.name == "test-onboarding-run" and r.levelno >= logging.INFO
    ]
    assert lines[0] == PLAN_LINE
    assert "Working out what your agent does." in lines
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
    engine = FakeEngine(rows)

    _run(engine, rows, policies=many)

    [(_, sent, _)] = engine.sent
    assert "P20 " in sent["policies"] and "P21 " not in sent["policies"]


def test_the_tasks_enabled_engine_rules_are_already_in_place() -> None:
    rows = _rows()

    class WithRules(FakeEngine):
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

    kinds = set(_by_kind(_run(FakeEngine(rows), rows, policies=POLICIES)))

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

    spans = {s.name: s for s in _report(_Run(rows)()).spans}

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

    spans = {s.name: s for s in _report(_Run(rows)()).spans}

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


def test_spans_read_in_part_never_claim_a_kind_of_span_is_missing() -> None:
    # The span pages stopped at their cap: a kind not among the spans read may be in
    # the ones not read.
    absent = {NO_LLM_SPANS, NO_RETRIEVAL_SPANS, NO_TOOL_SPANS, NO_READABLE_TOOL_CHOICE}
    for spans in (
        [_profile("job", "CHAIN")],
        [_profile("ChatOpenAI", "LLM")],
        [
            _profile("plan", "CHAIN").model_copy(update={"model_call": True}),
            _profile("search", "TOOL"),
        ],
    ):
        gaps = span_gaps(spans, calls_validate=False, complete=False)
        assert not absent & set(gaps.values()), gaps


def test_spans_read_in_part_never_claim_an_input_is_missing() -> None:
    # The one trace read holding `plan` lacks its input; the traces not read may not.
    plan = _profile("plan", "LLM").model_copy(
        update={"paths": [SpanPath(path="attributes.input.value", present=0, total=1)]},
    )
    spans = [plan, _profile("search", "TOOL"), _profile("kb", "RETRIEVER")]
    mark_retrievers(spans)

    assert "guardrail.prompt_injection" in span_gaps(spans, calls_validate=False)
    assert span_gaps(spans, calls_validate=False, complete=False) == {}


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


def test_the_published_span_schema_names_its_fields() -> None:
    schema = SpanProfile.model_json_schema(mode="serialization")

    assert {"name", "kind", "position", "traces", "paths"} <= set(schema["properties"])
    assert "lookup" not in schema["properties"]
    assert "paths" not in _profile("plan", "LLM").model_dump()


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


def _light_read(rows: list[dict[str, Any]]) -> TraceRead:
    return TraceRead.of(
        FakeEngine(rows).get,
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


def test_a_tool_name_that_leaks_is_not_published_as_a_look_up() -> None:
    def trace(start: datetime, tool: str) -> dict[str, Any]:
        trace_id = uuid.uuid4().hex
        call = _span(trace_id, "mcp.call_tool", "TOOL", start + timedelta(seconds=2))
        call["tool_name"] = tool
        return _trace(
            trace_id,
            [
                _span(trace_id, "support_agent", "AGENT", start, seconds=5),
                _span(trace_id, "plan", "LLM", start + timedelta(seconds=1)),
                call,
            ],
        )

    read = _light_read(
        [
            trace(_days_ago(i), ("get_status", "ops@example.com")[i % 2])
            for i in range(4)
        ]
    )
    # And in the whole traces the model read, a generic step naming each.
    read.add_read_lookups(
        [
            _old_trace_with(
                ("run_tool", None, {"tool": {"name": "ops@example.com"}}),
                ("run_tool", None, {"tool": {"name": "policy_kb"}}),
            ),
        ],
    )
    mark_relied_on(read.spans, read.span_tools, ["get_status", "policy_kb"])

    assert read.span_tools["mcp.call_tool"] == {"get_status"}
    assert read.span_tools["run_tool"] == {"policy_kb"}
    names = [t.name for t in lookup_tools(read.spans, read.span_tools)]
    assert names == ["get_status", "policy_kb"]
    assert not any("ops@example.com" in n for n in names)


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


def test_a_run_whose_span_pages_stopped_at_their_cap_claims_no_span_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [_agent_trace(_days_ago(i / 4)) for i in range(6)]

    def unavailable(result: Any) -> list[str]:
        return [
            f.title for f in _report(result).findings if ": unavailable: " in f.title
        ]

    # Read whole, these traces hold no retrieved material, and the read says so.
    assert any(NO_RETRIEVAL_SPANS in t for t in unavailable(_Run(rows)()))

    read = onboarding_report.read_span_rows

    def one_page(*args: Any, **kwargs: Any) -> Any:
        return read(*args, **{**kwargs, "page_size": 1, "max_pages": 1})

    monkeypatch.setattr(onboarding_report, "read_span_rows", one_page)
    result = _Run(rows)()

    # One full page, then the cap: the rest of the spans were never read.
    absent = (NO_LLM_SPANS, NO_RETRIEVAL_SPANS, NO_TOOL_SPANS, NO_READABLE_TOOL_CHOICE)
    assert not [t for t in unavailable(result) if any(a in t for a in absent)]


def test_a_busy_agents_read_line_says_only_the_newest_were_looked_at_closely(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(onboarding_report, "READ_TRACES", 5)
    caplog.set_level(logging.INFO, logger=logger.name)

    _Run([_agent_trace(_days_ago(i / 4)) for i in range(12)])()

    lines = [r.getMessage() for r in caplog.records if r.name == logger.name]
    assert (
        "Found 12 traces from the last 30 days (1 session, 1 user); "
        "looking closely at the newest 5."
    ) in lines


def test_totals_read_past_the_trace_list_cap_are_marked_partial(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=logger.name)
    rows = [_agent_trace(_days_ago(i / 4), session=f"session-{i}") for i in range(12)]

    whole = _report(_Run(rows)()).totals
    assert (whole.traces, whole.sessions, whole.partial) == (12, 12, False)
    # A Platform that does not declare the field still takes a whole read's totals.
    assert "partial" not in whole.model_dump(mode="json")

    read = onboarding_report.read_widening_window

    def one_page(*args: Any, **kwargs: Any) -> Any:
        return read(*args, **{**kwargs, "max_pages": 1})

    monkeypatch.setattr(onboarding_read, "MAX_TRACES", 5)
    monkeypatch.setattr(onboarding_report, "read_widening_window", one_page)
    caplog.clear()
    capped = _report(_Run(rows)()).totals

    # The trace count is the window's; the rest rest on the newest 5 rows read.
    assert (capped.traces, capped.sessions, capped.partial) == (12, 5, True)
    assert capped.model_dump(mode="json")["partial"] is True
    lines = [r.getMessage() for r in caplog.records if r.name == logger.name]
    assert (
        "Found 12 traces from the last 30 days (5 sessions, 1 user in the newest 5); "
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
    engine.run_tools.side_effect = PromptRejected(400)

    with pytest.raises(CallFailed):
        Calls(engine, attempts=EXPLORE_ATTEMPTS).run("onboarding_explore", {}, [], [])

    assert engine.run_tools.call_count == 1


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
    two_in = threading.Event()

    class Held:
        def run_tools(
            self,
            messages: Any,
            variables: Any,
            tools: Any,
            answer_only: bool = False,
            **where: Any,
        ) -> Any:
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
                if now[0] == 2:
                    two_in.set()
            try:
                both_in.wait(timeout=5)
            except threading.BrokenBarrierError:
                pass
            assert release.wait(timeout=5)
            with lock:
                now[0] -= 1
            return PromptCompletion(content="{}", cost_usd=0.0)

    calls = Calls(Held(), attempts=1)  # type: ignore[arg-type]
    threads = [
        threading.Thread(target=calls.run, args=("p", {}, [], [])) for _ in range(8)
    ]
    try:
        for t in threads:
            t.start()
        assert two_in.wait(timeout=5)
        with lock:
            in_flight = now[0]
    finally:
        release.set()
        for t in threads:
            t.join(timeout=5)

    assert not any(t.is_alive() for t in threads)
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


def test_the_fake_engine_serves_only_the_window_asked_for() -> None:
    rows = _rows(3)
    later = _support_trace(-1, "user-9", "session-9")
    engine = FakeEngine([*rows, later])
    window = {"task_ids": TASK_ID, "page": 0, "end_time": NOW.isoformat()}

    traces = engine.get(
        "/api/v1/traces",
        {
            **window,
            "start_time": (NOW - timedelta(days=30)).isoformat(),
            "page_size": 50,
        },
    )
    spans = engine.get(
        "/api/v1/traces/spans",
        {
            **window,
            "start_time": (NOW - timedelta(days=30)).isoformat(),
            "page_size": 500,
        },
    )

    assert traces["count"] == 3
    assert later["trace_id"] not in {s["trace_id"] for s in spans["spans"]}


def test_a_span_name_that_holds_personal_data_is_not_reported() -> None:
    def trace(start: datetime) -> dict[str, Any]:
        trace_id = uuid.uuid4().hex
        return _trace(
            trace_id,
            [
                _span(trace_id, "support_agent", "AGENT", start, seconds=5),
                _span(trace_id, "plan", "LLM", start + timedelta(seconds=1)),
                _span(
                    trace_id, "ops@example.com", "CHAIN", start + timedelta(seconds=2)
                ),
            ],
        )

    report = _report(_Run([trace(_days_ago(i)) for i in range(5)])())

    assert "plan" in report.span_names
    assert "ops@example.com" not in report.span_names
    assert "ops@example.com" not in {s.name for s in report.spans}


def test_a_connector_span_name_that_holds_personal_data_is_not_reported() -> None:
    # The connector id holds an ID number; once rewritten, the name no longer does.
    name = "mcp__aaaaaaaa-123-45-6789-aaaaaaaaaaaaaaa__search"

    def trace(start: datetime) -> dict[str, Any]:
        trace_id = uuid.uuid4().hex
        return _trace(
            trace_id,
            [
                _span(trace_id, "support_agent", "AGENT", start, seconds=5),
                _span(trace_id, "plan", "LLM", start + timedelta(seconds=1)),
                _span(trace_id, name, "TOOL", start + timedelta(seconds=2)),
            ],
        )

    report = _report(_Run([trace(_days_ago(i)) for i in range(5)])())

    assert "plan" in report.span_names
    assert public_span_name(name) == "mcp_app:search"
    assert "mcp_app:search" not in report.span_names
    assert name not in report.span_names


def test_a_connector_span_name_is_not_offered_as_a_span_to_match() -> None:
    # No stored span has the rewritten name, so a transform on it would match nothing.
    name = "mcp__deadbeef-abcd-abcd-abcd-abcdefabcdef__search"

    def trace(start: datetime) -> dict[str, Any]:
        trace_id = uuid.uuid4().hex
        return _trace(
            trace_id,
            [
                _span(trace_id, "support_agent", "AGENT", start, seconds=5),
                _span(trace_id, "plan", "LLM", start + timedelta(seconds=1)),
                _span(trace_id, name, "TOOL", start + timedelta(seconds=2)),
            ],
        )

    report = _report(_Run([trace(_days_ago(i)) for i in range(5)])())

    assert public_span_name(name) == "mcp_app:search"
    assert "plan" in report.span_names
    assert "mcp_app:search" not in report.span_names
    assert name not in report.span_names


@pytest.mark.parametrize(
    ("operation", "model_call"),
    [("embeddings", False), ("chat", True), (None, True)],
)
def test_an_untyped_span_is_a_model_call_by_its_gen_ai_operation(
    operation: str | None,
    model_call: bool,
) -> None:
    gen_ai: dict[str, Any] = {"request": {"model": "text-embedding-3-small"}}
    if operation:
        gen_ai["operation"] = {"name": operation}

    assert is_model_call({"span_name": "embed_query"}, {"gen_ai": gen_ai}) == model_call
