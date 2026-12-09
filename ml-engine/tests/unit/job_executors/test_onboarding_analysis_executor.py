"""The ONBOARDING_ANALYSIS job: it relays the GenAI Engine's analysis stream to the
job's log, uploads the result, and on any failure uploads a failed one.

The engine is a fake that plays back a recorded stream (`FakeEngine`); the upload
tests run the Platform uploader against a stub transport."""

import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterator
from unittest.mock import MagicMock

import arthur_client.api_bindings as api_bindings
import pytest
import requests
from arthur_client.api_bindings import ApiClient, Configuration
from pydantic import BaseModel, ValidationError

from arthur_client_support import ONBOARDING_ANALYSIS_SUPPORTED
from job_executors import onboarding_analysis_executor
from job_executors.onboarding_analysis_executor import (
    ONBOARDING_WINDOW,
    PLAN_LINE,
    AnalysisWindow,
    Finding,
    OnboardingAnalysisError,
    OnboardingAnalysisExecutor,
    OnboardingAnalysisJobSpec,
    OnboardingAnalysisResult,
    OnboardingEngineMissing,
    OnboardingError,
    OnboardingErrorCode,
    OnboardingOutcome,
    OnboardingReport,
    OnboardingResultNotSent,
    OnboardingStreamEnded,
    PlatformOnboardingResultUploader,
    SampleSummary,
    SkippedInsight,
    SpanProfile,
    Totals,
    TracesInHour,
    TracesOnDay,
)
from job_executors.onboarding_engine_client import HttpEngineClient, StreamEvent

NOW = datetime(2026, 11, 17, 12, 0, 0, tzinfo=timezone.utc)
TASK_ID = "1f6e3c52-6d0c-4f7e-9a51-3c1d1e2a9b10"
POLICIES = [
    {
        "alias": "P1",
        "name": "No personal data",
        "rules": [{"name": "PII", "metric_name": "pii", "measures": "personal data"}],
    },
]
READ_LINE = (
    "Found 24 traces from the last 30 days (8 sessions, 6 users); "
    "looking closely at all of them."
)
OUTLINE_LINE = "Reading a few of them in full to work out what your agent does."
UNDERSTAND_LINE = "Working out what your agent does."


def _completed_result() -> OnboardingAnalysisResult:
    """A completed result shaped as the engine's analysis makes one."""
    return OnboardingAnalysisResult(
        outcome=OnboardingOutcome.COMPLETED,
        report=OnboardingReport(
            window=AnalysisWindow(start=NOW - timedelta(days=30), end=NOW),
            totals=Totals(
                traces=24,
                sessions=8,
                end_users=6,
                error_rate=0.0,
                p95_latency_ms=4000.0,
                token_cost=0.48,
                traces_per_day=[TracesOnDay(date=date(2026, 11, 16), traces=24)],
                traces_per_hour_avg=[TracesInHour(hour_utc=0, traces=0.8)],
                quietest_hour_utc=0,
            ),
            sample=SampleSummary(traces=24),
            calls_validate=False,
            span_names=["ChatOpenAI", "lookup_order", "support_agent"],
            spans=[
                SpanProfile(name="support_agent", kind="AGENT", position=0, traces=24),
                SpanProfile(
                    name="ChatOpenAI",
                    kind="LLM",
                    position=1,
                    traces=24,
                    model_call=True,
                ),
            ],
            findings=[
                Finding(
                    kind="profile",
                    title="Agent profile",
                    detail="Answers questions about orders.",
                    basis="sample",
                ),
                Finding(
                    kind="policy.match.P1",
                    title="No personal data",
                    basis="sample",
                    values={"strength": 2.0},
                ),
            ],
            skipped=[SkippedInsight(kind="eval.tool_selection", reason="x")],
        ),
    )


def _insufficient_result() -> OnboardingAnalysisResult:
    result = _completed_result()
    assert result.report is not None
    return OnboardingAnalysisResult(
        outcome=OnboardingOutcome.INSUFFICIENT_TRACES,
        report=OnboardingReport(
            window=result.report.window, totals=result.report.totals
        ),
    )


def _failed_result() -> OnboardingAnalysisResult:
    return OnboardingAnalysisResult(
        outcome=OnboardingOutcome.FAILED,
        error=OnboardingError(
            code=OnboardingErrorCode.INTERNAL,
            message="The analysis failed (ValueError).",
        ),
    )


def progress(line: str, level: str = "info") -> StreamEvent:
    return StreamEvent(
        event="progress",
        data=f'{{"line": {_json(line)}, "level": "{level}"}}',
    )


def heartbeat(line: str) -> StreamEvent:
    return StreamEvent(event="heartbeat", data=f'{{"line": {_json(line)}}}')


def result_event(result: OnboardingAnalysisResult) -> StreamEvent:
    return StreamEvent(event="result", data=result.model_dump_json())


def _json(text: str) -> str:
    return json.dumps(text)


# A stream as the engine sends it for an analysis that completes: its lines, a
# heartbeat while understanding runs long, "Done.", then the result.
RECORDED = [
    progress(PLAN_LINE),
    progress(READ_LINE),
    progress(OUTLINE_LINE),
    progress(UNDERSTAND_LINE),
    heartbeat(f"{UNDERSTAND_LINE} (still working, 0:08)"),
    progress("Matching your policies."),
    progress("Done."),
    result_event(_completed_result()),
]


class FakeEngine:
    """Plays back `events` as the engine's stream, recording what it was asked."""

    def __init__(self, events: list[StreamEvent], error: Exception | None = None):
        self.events = events
        self.error = error
        self.asked: list[tuple[str, dict[str, Any]]] = []

    def analyse(self, task_id: str, body: BaseModel) -> Iterator[StreamEvent]:
        self.asked.append((task_id, body.model_dump(mode="json")))
        yield from self.events
        if self.error is not None:
            raise self.error

    def analyse_external(self, body: BaseModel) -> Iterator[StreamEvent]:
        """As `analyse`, recorded with no task: the traces are in `body`."""
        return self.analyse(EXTERNAL, body)


# What `FakeEngine` records as the task of an analysis of traces sent with the request
EXTERNAL = "external"


class _Run:
    """One run of the job over a `FakeEngine`, with a mock uploader and the job's
    logger recording each line it is told, with its level."""

    job_id = "job-1"

    def __init__(
        self,
        events: list[StreamEvent] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.engine = FakeEngine(RECORDED if events is None else events, error)
        self.uploader = MagicMock()
        self.logger = logging.getLogger(f"test-onboarding-job-{id(self)}")
        self.logger.setLevel(logging.DEBUG)
        # The job's connector, for an agent whose traces are in another tool
        self.connector = MagicMock()
        self.connector_constructor = MagicMock()
        self.connector_constructor.get_connector_from_spec.return_value = self.connector
        self.executor = OnboardingAnalysisExecutor(
            self.uploader,
            self.logger,
            engine_client=self.engine,
            connector_constructor=self.connector_constructor,
        )

    def spec(self, **fields: Any) -> dict[str, Any]:
        return {
            "connector_id": "connector-1",
            "address": {"task_id": TASK_ID},
            **fields,
        }

    def __call__(self, **fields: Any) -> OnboardingAnalysisResult:
        return self.executor.execute(self.job_id, "run-1", self.spec(**fields))

    def uploaded(self) -> list[OnboardingAnalysisResult]:
        return [c.args[2] for c in self.uploader.upload.call_args_list]


def _lines(caplog: pytest.LogCaptureFixture, run: _Run) -> list[tuple[str, str]]:
    return [
        (r.levelname, r.getMessage())
        for r in caplog.records
        if r.name == run.logger.name
    ]


# --- The relay -----------------------------------------------------------------------------


def test_the_job_logs_each_line_of_the_stream_verbatim_in_order_then_uploads(
    caplog: pytest.LogCaptureFixture,
) -> None:
    run = _Run()
    caplog.set_level(logging.DEBUG)
    order: list[str] = []
    run.uploader.upload.side_effect = lambda *args: order.append("upload")

    result = run()

    assert _lines(caplog, run) == [
        ("INFO", PLAN_LINE),
        ("INFO", READ_LINE),
        ("INFO", OUTLINE_LINE),
        ("INFO", UNDERSTAND_LINE),
        ("INFO", f"{UNDERSTAND_LINE} (still working, 0:08)"),
        ("INFO", "Matching your policies."),
        ("INFO", "Done."),
        # As before the analysis moved: the one line after "Done.", before the upload.
        ("INFO", "Onboarding analysis job-1 ended completed"),
    ]
    assert result == _completed_result()
    assert run.uploaded() == [_completed_result()]


def test_a_heartbeat_is_logged_as_its_whole_line_never_as_a_bare_heartbeat(
    caplog: pytest.LogCaptureFixture,
) -> None:
    beat = "Matching your policies. (still working, 1:15)"
    run = _Run([heartbeat(beat), result_event(_insufficient_result())])
    caplog.set_level(logging.DEBUG)

    run()

    [first, _ended] = _lines(caplog, run)
    assert first == ("INFO", beat)
    # The format the wizard strips to keep showing the line it has.
    assert first[1].endswith(" (still working, 1:15)")
    assert "heartbeat" not in first[1]


def test_a_warning_line_is_logged_as_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    line = "The follow-up could not run (ConnectionError); the first answer stands."
    run = _Run([progress(line, "warning"), result_event(_insufficient_result())])
    caplog.set_level(logging.DEBUG)

    run()

    assert _lines(caplog, run)[0] == ("WARNING", line)


def test_the_request_carries_the_spec_and_a_session_per_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ONBOARDING_PROMPT_VERSIONS", "onboarding_understand=3")
    run = _Run()

    run(
        min_traces=5,
        sample_size=200,
        policies=POLICIES,
        eval_paths=["attributes.input.value"],
        start_timestamp="2026-11-10T00:00:00",
    )
    run.executor.execute(run.job_id, "run-2", run.spec())

    [(task_id, body), (_, retry)] = run.engine.asked
    assert task_id == TASK_ID
    assert body == {
        "session_id": "onboarding_analysis:job-1:run-1",
        "connector_id": "connector-1",
        "sample_size": 200,
        "start_timestamp": "2026-11-10T00:00:00Z",
        "end_timestamp": None,
        "min_traces": 5,
        "policies": [{**POLICIES[0], "description": None}],
        "eval_paths": ["attributes.input.value"],
        "prompt_versions": {"onboarding_understand": "3"},
    }
    # A retried run is a trace of its own in the engine.
    assert retry["session_id"] == "onboarding_analysis:job-1:run-2"


@pytest.mark.parametrize(
    ("events", "error", "raised", "message"),
    [
        # The engine's analysis failed: the type it named, never its message.
        (
            [
                progress(PLAN_LINE),
                StreamEvent(event="error", data='{"message": "RuntimeError"}'),
            ],
            None,
            OnboardingAnalysisError,
            "The analysis failed (RuntimeError).",
        ),
        # The stream ended without a result or an error.
        (
            [progress(PLAN_LINE), progress(READ_LINE)],
            None,
            OnboardingStreamEnded,
            "The analysis failed (OnboardingStreamEnded).",
        ),
        # The connection dropped mid-stream.
        (
            [progress(PLAN_LINE)],
            requests.exceptions.ChunkedEncodingError("gone"),
            requests.exceptions.ChunkedEncodingError,
            "The analysis failed (ChunkedEncodingError).",
        ),
    ],
)
def test_a_stream_that_fails_or_ends_early_uploads_a_failed_result_and_fails(
    events: list[StreamEvent],
    error: Exception | None,
    raised: type[Exception],
    message: str,
) -> None:
    run = _Run(events, error)

    with pytest.raises(raised):
        run()

    # One attempt: the engine was asked once, and one failed result was sent.
    assert len(run.engine.asked) == 1
    [result] = run.uploaded()
    assert result.outcome == OnboardingOutcome.FAILED
    assert result.report is None
    assert result.error is not None
    assert result.error.code == OnboardingErrorCode.INTERNAL
    assert result.error.message == message


def test_a_result_that_breaks_the_platform_model_is_not_uploaded_as_it_is() -> None:
    bad = StreamEvent(
        event="result",
        data='{"outcome": "completed", "report": null, "trace_text": "x"}',
    )
    run = _Run([bad])

    with pytest.raises(ValidationError):
        run()

    [result] = run.uploaded()
    assert result.outcome == OnboardingOutcome.FAILED


def test_a_provider_projects_traces_are_read_through_its_connector_and_sent() -> None:
    run = _Run()
    run.connector.provider_project_field = "agent_name"
    traces = [{"trace_id": "trace-1", "spans": [{"span_id": "span-1"}]}]
    run.connector.read.return_value = traces

    result = run.executor.execute(
        run.job_id,
        "run-1",
        run.spec(address={"provider_project": "order_helper"}, sample_size=800),
    )

    run.connector_constructor.get_connector_from_spec.assert_called_once_with(
        "connector-1",
    )
    dataset, start, end = run.connector.read.call_args.args
    assert {f.key: f.value for f in dataset.dataset_locator.fields} == {
        "agent_name": "order_helper",
    }
    assert end - start == ONBOARDING_WINDOW
    # A read returns at most a page of 500 traces
    pagination = run.connector.read.call_args.kwargs["pagination_options"]
    assert pagination.page_params == (1, 500)
    [(task, body)] = run.engine.asked
    assert task == EXTERNAL
    assert body["traces"] == traces
    assert body["session_id"] == "onboarding_analysis:job-1:run-1"
    assert result == _completed_result()


def test_a_connector_that_cannot_read_a_provider_project_fails() -> None:
    run = _Run()
    run.connector.provider_project_field = None
    spec = run.spec(address={"provider_project": "phoenix-project"})

    with pytest.raises(ValueError, match="cannot read a trace provider's project"):
        run.executor.execute(run.job_id, "run-1", spec)

    assert run.engine.asked == []
    [result] = run.uploaded()
    assert result.outcome == OnboardingOutcome.FAILED


def test_without_a_genai_engine_the_analysis_fails() -> None:
    uploader = MagicMock()
    executor = OnboardingAnalysisExecutor(uploader, logging.getLogger("test"))

    with pytest.raises(OnboardingEngineMissing):
        executor.execute("job-1", "run-1", _Run().spec())

    [result] = [c.args[2] for c in uploader.upload.call_args_list]
    assert result.outcome == OnboardingOutcome.FAILED
    assert result.error is not None
    assert result.error.message == "The analysis failed (OnboardingEngineMissing)."


def test_a_malformed_spec_uploads_a_failed_result_and_fails() -> None:
    run = _Run()
    # No connector_id, and min_traces not a number: the spec as the Platform sent it.
    raw_spec = {"address": {"task_id": TASK_ID}, "min_traces": "ten"}

    with pytest.raises(ValidationError):
        run.executor.execute(run.job_id, "run-1", raw_spec)

    assert run.engine.asked == []
    [result] = run.uploaded()
    assert result.outcome == OnboardingOutcome.FAILED
    assert result.error is not None
    assert result.error.message == "The analysis failed (ValidationError)."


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


def test_a_failed_upload_after_a_failure_reaches_the_job_log() -> None:
    run = _Run([])
    upload_error = ConnectionError("platform down")
    run.uploader.upload.side_effect = upload_error
    job_errors = MagicMock()
    run.executor.logger = MagicMock(error=job_errors)
    run.executor._analyse = MagicMock(  # type: ignore[method-assign]
        side_effect=ValueError("analysis broke"),
    )

    with pytest.raises(ValueError):
        run.executor.execute(run.job_id, "run-1", run.spec())

    [call] = job_errors.call_args_list
    assert call.kwargs["exc_info"] is upload_error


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


def test_a_result_not_sent_is_replaced_by_a_failed_one() -> None:
    run = _Run([result_event(_insufficient_result())])
    run.uploader.upload.side_effect = [OnboardingResultNotSent("ValueError"), None]

    with pytest.raises(OnboardingResultNotSent):
        run()

    first, second = run.uploaded()
    assert first.outcome == OnboardingOutcome.INSUFFICIENT_TRACES
    assert second.outcome == OnboardingOutcome.FAILED
    assert second.error is not None
    assert second.error.message == "The analysis failed (OnboardingResultNotSent)."


@pytest.mark.skipif(
    not ONBOARDING_ANALYSIS_SUPPORTED,
    reason="this arthur-client cannot run onboarding analysis jobs",
)
def test_a_completed_result_is_a_valid_platform_upload() -> None:
    # The Platform refuses any field it does not declare. Building the client's own
    # body model from a completed result checks the two sides still agree.
    result = _completed_result()
    assert result.report is not None

    body = api_bindings.PutOnboardingAnalysisResult.from_dict(
        result.model_dump(mode="json")
    )

    assert body.outcome.value == "completed"
    assert body.report.totals.traces == 24
    assert body.report.span_names == result.report.span_names
    assert [f.kind for f in body.report.findings] == [
        f.kind for f in result.report.findings
    ]
    if hasattr(body.report, "spans"):
        assert [s.name for s in body.report.spans] == [
            s.name for s in result.report.spans
        ]


def test_a_recorded_sse_stream_from_the_engine_is_logged_line_for_line(
    httpserver: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The bytes the engine's route writes, as `format_sse` writes them.
    body = "".join(f"event: {e.event}\ndata: {e.data}\n\n" for e in RECORDED).encode()
    httpserver.expect_request(
        f"/api/v1/tasks/{TASK_ID}/onboarding/analysis",
        method="POST",
        headers={"Authorization": "Bearer engine-key"},
    ).respond_with_data(body, content_type="text/event-stream; charset=utf-8")
    run = _Run()
    run.executor.engine_client = HttpEngineClient(httpserver.url_for("/"), "engine-key")
    caplog.set_level(logging.DEBUG)

    result = run()

    assert [line for _, line in _lines(caplog, run)] == [
        PLAN_LINE,
        READ_LINE,
        OUTLINE_LINE,
        UNDERSTAND_LINE,
        f"{UNDERSTAND_LINE} (still working, 0:08)",
        "Matching your policies.",
        "Done.",
        "Onboarding analysis job-1 ended completed",
    ]
    assert run.uploaded() == [result] == [_completed_result()]
