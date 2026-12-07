"""OnboardingAnalysisExecutor over fixture trace sets: what it reads, the result it
uploads, and what the wizard and the job's trace are told.

The GenAI Engine is a fake (`onboarding_fixtures.ThreeStepEngine`) serving the rows on
its trace addresses; everything after it is real.
"""

import logging
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock, patch

import arthur_client.api_bindings as api_bindings
import pytest
from arthur_client.api_bindings import ApiClient, Configuration
from pydantic import ValidationError

from arthur_client_support import ONBOARDING_ANALYSIS_SUPPORTED
from config import Config
from job_executors import onboarding_analysis_executor
from job_executors.onboarding_analysis_executor import (
    NO_LLM_SPANS,
    NO_RETRIEVAL_SPANS,
    NO_TOOL_SPANS,
    OnboardingAddress,
    OnboardingAnalysisExecutor,
    OnboardingAnalysisJobSpec,
    OnboardingAnalysisResult,
    OnboardingEngineMissing,
    OnboardingError,
    OnboardingErrorCode,
    OnboardingOutcome,
    OnboardingResultNotSent,
    PlatformOnboardingResultUploader,
    SampleSummary,
    SpanProfile,
    lookup_caps,
    lookup_tools,
    mark_relied_on,
    mark_retrievers,
    span_gaps,
)
from job_executors.onboarding_result import PLAN_LINE
from tests.unit.job_executors.onboarding_fixtures import (
    NOW,
    POLICIES,
    TASK_ID,
    ThreeStepEngine,
    _agent_trace,
    _by_kind,
    _days_ago,
    _report,
    _Run,
    _rows,
    _run,
    _span,
    _trace,
    _validate_only_trace,
    logger,
)

GUARDRAIL_SPAN_NAMES = ["guardrail.validate_prompt", "guardrail.validate_response"]
AGENT_SPAN_NAMES = ["ChatOpenAI", "lookup_order", "support_agent"]


def _failed_result() -> OnboardingAnalysisResult:
    return OnboardingAnalysisResult(
        outcome=OnboardingOutcome.FAILED,
        error=OnboardingError(
            code=OnboardingErrorCode.INTERNAL,
            message="The analysis failed (ValueError).",
        ),
    )


def _no_model(rows: list[dict[str, Any]]) -> ThreeStepEngine:
    """A GenAI Engine that serves `rows` but has no default model."""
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


def test_raw_data_disabled_does_not_stop_the_analysis() -> None:
    # The traces are analysed on this engine and only the result leaves it, so the
    # raw data setting, which guards data fetch jobs, does not apply.
    run = _Run(_rows(n=20))

    with patch.object(Config, "settings") as settings:
        settings.as_dict.return_value = {"FETCH_RAW_DATA_ENABLED": "false"}
        result = run()

    assert result.outcome == OnboardingOutcome.COMPLETED
    assert _report(result).totals.traces == 20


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


def test_a_run_that_fails_uploads_a_failed_result_and_fails() -> None:
    run = _Run([])
    run.engine.get = MagicMock(side_effect=RuntimeError("customer text from a trace"))  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        run.executor.execute(run.job_id, "run-1", run.spec())

    [(job_id, job_run_id, result)] = [
        c.args for c in run.uploader.upload.call_args_list
    ]
    assert (job_id, job_run_id) == (run.job_id, "run-1")
    assert result.outcome == OnboardingOutcome.FAILED
    assert result.report is None
    assert result.error is not None
    assert result.error.code == OnboardingErrorCode.INTERNAL
    # The type only: an exception's message can echo what was read.
    assert result.error.message == "The analysis failed (RuntimeError)."


def test_a_provider_project_is_not_read_yet() -> None:
    run = _Run([])
    spec = OnboardingAnalysisJobSpec(
        connector_id="connector-1",
        address=OnboardingAddress(provider_project="phoenix-project"),
    )

    with pytest.raises(NotImplementedError):
        run.executor.execute(run.job_id, "run-1", spec)

    assert run.engine.asked == []
    [result] = [c.args[2] for c in run.uploader.upload.call_args_list]
    assert result.outcome == OnboardingOutcome.FAILED


def test_without_a_genai_engine_the_analysis_fails() -> None:
    uploader = MagicMock()
    executor = OnboardingAnalysisExecutor(uploader, logger, now=lambda: NOW)

    with pytest.raises(OnboardingEngineMissing):
        executor.execute("job-1", "run-1", _Run([]).spec())

    [result] = [c.args[2] for c in uploader.upload.call_args_list]
    assert result.outcome == OnboardingOutcome.FAILED
    assert result.error is not None
    assert result.error.message == "The analysis failed (OnboardingEngineMissing)."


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


def _unreachable_client() -> ApiClient:
    return ApiClient(Configuration(host="http://127.0.0.1:9"))


class _FakeResultBody:
    """Stands in for the client's PutOnboardingAnalysisResult: keeps the JSON it was
    built from."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "_FakeResultBody":
        return cls(data)


def test_the_upload_puts_the_result_on_this_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[ApiClient, dict[str, Any]]] = []

    class FakeOnboardingApi:
        def __init__(self, client: ApiClient) -> None:
            self.client = client

        def put_onboarding_analysis_result(self, **kwargs: Any) -> None:
            calls.append((self.client, kwargs))

    monkeypatch.setattr(
        api_bindings, "OnboardingV1Api", FakeOnboardingApi, raising=False
    )
    monkeypatch.setattr(
        api_bindings, "PutOnboardingAnalysisResult", _FakeResultBody, raising=False
    )
    client = _unreachable_client()
    result = _failed_result()

    PlatformOnboardingResultUploader(client).upload("job-1", "run-1", result)

    [(used_client, kwargs)] = calls
    assert used_client is client
    assert kwargs["job_id"] == "job-1"
    assert kwargs["job_run_id"] == "run-1"
    # The body is exactly the JSON the result dumps to, nothing added or dropped.
    assert kwargs["put_onboarding_analysis_result"].data == result.model_dump(
        mode="json"
    )


def test_a_result_the_client_rejects_is_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    put = MagicMock()

    class RejectingBody:
        @classmethod
        def from_dict(cls, data: dict[str, Any]) -> "RejectingBody":
            raise ValueError("field not declared")

    monkeypatch.setattr(
        api_bindings,
        "OnboardingV1Api",
        lambda client: MagicMock(put_onboarding_analysis_result=put),
        raising=False,
    )
    monkeypatch.setattr(
        api_bindings, "PutOnboardingAnalysisResult", RejectingBody, raising=False
    )
    result = _failed_result()

    with pytest.raises(OnboardingResultNotSent):
        PlatformOnboardingResultUploader(_unreachable_client()).upload(
            "job", "run", result
        )
    put.assert_not_called()


def test_a_result_not_sent_is_replaced_by_a_failed_one() -> None:
    run = _Run([])
    run.uploader.upload.side_effect = [OnboardingResultNotSent("ValueError"), None]

    with pytest.raises(OnboardingResultNotSent):
        run.executor.execute(run.job_id, "run-1", run.spec())

    first, second = [c.args[2] for c in run.uploader.upload.call_args_list]
    assert first.outcome == OnboardingOutcome.INSUFFICIENT_TRACES
    assert second.outcome == OnboardingOutcome.FAILED
    assert second.error is not None
    assert second.error.message == "The analysis failed (OnboardingResultNotSent)."


def test_a_result_not_sent_is_not_recorded_as_ok_in_the_job_trace() -> None:
    rows = [_agent_trace(_days_ago(i)) for i in range(12)]
    engine = _no_model(rows)
    run = _Run(rows, engine_client=engine)
    run.uploader.upload.side_effect = [OnboardingResultNotSent("ValueError"), None]

    with pytest.raises(OnboardingResultNotSent):
        run.executor.execute(run.job_id, "run-1", run.spec())

    # The wizard was sent a failed result, and the job's trace says the same.
    [summary] = engine.summaries
    assert summary["status"] == "error"
    assert summary["status_message"] == "OnboardingResultNotSent"
    assert summary["output"]["outcome"] == "failed"


def test_a_failed_upload_after_a_failure_reaches_the_job_log_by_type_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    run = _Run([])
    run.uploader.upload.side_effect = ConnectionError("platform down")
    job_errors = MagicMock()
    run.executor.logger = MagicMock(error=job_errors)
    run.executor._analyse = MagicMock(  # type: ignore[method-assign]
        side_effect=ValueError("user jo@example.com said"),
    )

    with caplog.at_level(
        logging.ERROR,
        logger=onboarding_analysis_executor.engine_logger.name,
    ):
        with pytest.raises(ValueError):
            run.executor.execute(run.job_id, "run-1", run.spec())

    # The job's logger, whose errors go to the Platform: the upload error's type, and no
    # traceback, which would carry the analysis error as its context.
    [call] = job_errors.call_args_list
    assert "ConnectionError" in call.args[0]
    assert "exc_info" not in call.kwargs
    # The engine's own log keeps both.
    assert "jo@example.com" in caplog.text
    assert "platform down" in caplog.text


def test_a_window_start_without_an_offset_is_read_as_utc() -> None:
    spec = OnboardingAnalysisJobSpec.model_validate(
        {
            "connector_id": "connector-1",
            "address": {"task_id": TASK_ID},
            "start_timestamp": "2026-11-10T00:00:00",
        },
    )

    start, end = spec.window(NOW)

    assert start == datetime(2026, 11, 10, tzinfo=timezone.utc)
    assert end - start == timedelta(days=7, hours=12)


def test_a_spec_that_still_sends_max_root_spans_is_read_without_it() -> None:
    # Nothing bounded the read by it, so the spec no longer declares it, and a Platform
    # that still sends it is not refused.
    spec = OnboardingAnalysisJobSpec.model_validate(
        {
            "connector_id": "connector-1",
            "address": {"task_id": TASK_ID},
            "max_root_spans": 100_000,
        },
    )

    assert "max_root_spans" not in spec.model_dump()


def test_the_spec_parses_with_and_without_policies() -> None:
    base = {"connector_id": "c", "address": {"task_id": TASK_ID}}

    assert OnboardingAnalysisJobSpec.model_validate(base).policies == []
    spec = OnboardingAnalysisJobSpec.model_validate({**base, "policies": POLICIES})
    assert spec.policies[0].alias == "P1"
    assert spec.policies[0].description is None
    nulls = {**POLICIES[0], "rules": None}
    assert (
        OnboardingAnalysisJobSpec.model_validate({**base, "policies": [nulls]})
        .policies[0]
        .rules
        == []
    )


def test_a_client_without_the_route_cannot_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(api_bindings, "OnboardingV1Api", raising=False)
    result = _failed_result()
    with pytest.raises(NotImplementedError, match="onboarding result route"):
        PlatformOnboardingResultUploader(_unreachable_client()).upload(
            "job", "run", result
        )


@pytest.mark.skipif(
    not ONBOARDING_ANALYSIS_SUPPORTED,
    reason="this arthur-client cannot run onboarding analysis jobs",
)
def test_a_completed_result_is_a_valid_platform_upload() -> None:
    # The Platform refuses any field it does not declare. Building the client's own
    # body model from a real run's result checks the two sides still agree.
    rows = _rows(n=20)
    result = _Run(rows)(policies=POLICIES)
    assert result.outcome == OnboardingOutcome.COMPLETED

    body = api_bindings.PutOnboardingAnalysisResult.from_dict(
        result.model_dump(mode="json")
    )

    assert body.outcome.value == "completed"
    assert body.report.totals.traces == 20
    assert body.report.span_names == _report(result).span_names
    assert [f.kind for f in body.report.findings] == [
        f.kind for f in _report(result).findings
    ]


@pytest.mark.skipif(
    not ONBOARDING_ANALYSIS_SUPPORTED,
    reason="this arthur-client cannot run onboarding analysis jobs",
)
def test_the_engine_does_not_take_jobs_it_cannot_upload() -> None:
    # The engine declares on dequeue that it runs these jobs as soon as its client can,
    # so with such a client the upload must reach the transport as the route's PUT: the
    # generated API and body model run, only the transport is a stub.
    transport = MagicMock(wraps=_unreachable_client())
    transport.call_api = MagicMock()
    transport.response_deserialize = MagicMock()
    result = _failed_result()

    PlatformOnboardingResultUploader(transport).upload("job", "run", result)

    method, url, *_ = transport.call_api.call_args.args
    assert method == "PUT"
    assert url.endswith("/api/v1/jobs/job/runs/run/onboarding_result")


# --- What reaches the wizard ---------------------------------------------------------------


def test_a_malformed_spec_uploads_a_failed_result_and_fails() -> None:
    run = _Run([])
    # No connector_id, and min_traces not a number: the spec as the Platform sent it.
    raw_spec = {"address": {"task_id": TASK_ID}, "min_traces": "ten"}

    with pytest.raises(ValidationError):
        run.executor.execute(run.job_id, "run-1", raw_spec)

    assert run.engine.asked == []
    [result] = [c.args[2] for c in run.uploader.upload.call_args_list]
    assert result.outcome == OnboardingOutcome.FAILED
    assert result.error is not None
    assert result.error.message == "The analysis failed (ValidationError)."


def test_span_names_stay_within_the_platform_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(onboarding_analysis_executor, "MAX_SPAN_NAMES", 2)
    too_long = "x" * (onboarding_analysis_executor.MAX_SPAN_NAME_LENGTH + 1)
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


def test_the_job_reports_its_steps_and_result_for_its_trace() -> None:
    rows = [_agent_trace(_days_ago(i)) for i in range(12)]
    engine = _no_model(rows)

    result = _Run(rows, engine_client=engine)()

    [summary] = engine.summaries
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


def test_the_job_trace_keeps_each_findings_verdict() -> None:
    rows = _rows()
    engine = ThreeStepEngine(rows)

    _run(engine, rows, policies=POLICIES)

    [summary] = engine.summaries
    findings = summary["output"]["findings"]
    assert findings["guardrail.pii"] == "yes"
    # Unavailable on these spans: not recommended, whatever the model said.
    assert findings["eval.groundedness"] == "no"
    assert findings["policy.match.P1"] == "yes"
    # The profile gives no verdict.
    assert "profile" not in findings
    assert summary["output"]["llm_calls"] == 2


def test_a_summary_that_cannot_be_sent_does_not_fail_the_job() -> None:
    rows = [_agent_trace(_days_ago(i)) for i in range(12)]
    engine = _no_model(rows)
    engine.report_session = MagicMock(side_effect=ConnectionError())  # type: ignore[method-assign]

    result = _Run(rows, engine_client=engine)()

    assert result.outcome == OnboardingOutcome.COMPLETED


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
        k for k in kinds if k.startswith("policy.") and not k.startswith("policy.match.")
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


@pytest.mark.skipif(
    not ONBOARDING_ANALYSIS_SUPPORTED,
    reason="this arthur-client cannot run onboarding analysis jobs",
)
def test_the_span_profile_is_a_valid_platform_upload() -> None:
    rows = [_agent_trace(_days_ago(i)) for i in range(20)]
    result = _Run(rows)()
    body = api_bindings.PutOnboardingAnalysisResult.from_dict(
        result.model_dump(mode="json")
    )
    if not hasattr(body.report, "spans"):
        pytest.skip("this arthur-client predates the span profile")
    assert [s.name for s in body.report.spans] == [
        s.name for s in _report(result).spans
    ]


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


# --- Progress ----------------------------------------------------------------------------


def test_a_long_wait_repeats_the_last_line_marked_a_short_one_says_nothing() -> None:
    said: list[str] = []
    # Released once per line, so the test waits for the worker, not for the scheduler.
    heard = threading.Semaphore(0)

    def hear(line: str) -> None:
        said.append(line)
        heard.release()

    job_logger = MagicMock()
    job_logger.info.side_effect = hear
    now = [0.0]
    progress = onboarding_analysis_executor.Progress(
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
    job_logger.info.side_effect = said.append
    progress = onboarding_analysis_executor.Progress(job_logger)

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
    progress = onboarding_analysis_executor.Progress(job_logger, clock=lambda: now[0])
    progress.say("Reading your traces.")
    now[0] = 8.0
    newer = threading.Thread(target=progress.say, args=("Matching Arthur's checks.",))

    def info(line: str) -> None:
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
        onboarding_analysis_executor.heartbeat_line("Matching your policies.", 75.9)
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
    real_progress = onboarding_analysis_executor.Progress
    monkeypatch.setattr(
        onboarding_analysis_executor,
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
    return onboarding_analysis_executor.Totals(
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
    read_line = onboarding_analysis_executor.read_line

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
    monkeypatch.setattr(onboarding_analysis_executor, "THREE_STEP_TRACES", 5)
    caplog.set_level(logging.INFO, logger=logger.name)

    _Run([_agent_trace(_days_ago(i / 4)) for i in range(12)])(min_traces=1)

    lines = [r.getMessage() for r in caplog.records if r.name == logger.name]
    assert (
        "Found 12 traces from the last 30 days (1 session, 1 user); "
        "looking closely at the newest 5."
    ) in lines
