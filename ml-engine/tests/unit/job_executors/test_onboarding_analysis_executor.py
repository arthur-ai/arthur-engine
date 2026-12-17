"""The ONBOARDING_ANALYSIS job: it starts the analysis in the GenAI Engine, reads the
run until it ends while logging each new progress line to the job's log, uploads the
result, and on any failure uploads a failed one.

The engine is a fake with the generated `OnboardingApi`'s two methods that plays back
recorded reads of a run (`FakeEngine`), on a fake clock that `sleep` moves, so nothing
waits; the upload tests run the Platform uploader against a stub transport."""

import copy
import json
import logging
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import arthur_client.api_bindings as api_bindings
import genai_client
import pytest
import urllib3
from arthur_client.api_bindings import ApiClient, Configuration
from arthur_client.api_bindings.exceptions import ApiException, ServiceException
from genai_client import ApiClient as GenaiApiClient
from genai_client import Configuration as GenaiConfiguration
from genai_client import (
    OnboardingAnalysisRequest,
    OnboardingAnalysisResult,
    OnboardingAnalysisRun,
    OnboardingApi,
    OnboardingError,
    OnboardingErrorCode,
    OnboardingOutcome,
)
from pydantic import ValidationError

from arthur_client_support import ONBOARDING_ANALYSIS_SUPPORTED
from job_executors.onboarding_analysis_executor import (
    EXTERNAL_GET_METHOD,
    EXTERNAL_REQUEST_MODEL,
    EXTERNAL_START_METHOD,
    HEARTBEAT_SECONDS,
    MAX_CONSECUTIVE_READ_FAILURES,
    ONBOARDING_WINDOW,
    PLAN_LINE,
    POLL_SECONDS,
    PRECOMPUTED_INSIGHTS_ENV,
    REQUEST_TIMEOUT_SECONDS,
    RESULT_UPLOAD_ATTEMPTS,
    WAIT_CEILING,
    OnboardingAnalysisError,
    OnboardingAnalysisExecutor,
    OnboardingAnalysisJobSpec,
    OnboardingAnalysisTimedOut,
    OnboardingEngineMissing,
    OnboardingResultMissing,
    OnboardingResultNotSent,
    OnboardingTracesNotRead,
    PlatformOnboardingResultUploader,
    heartbeat_line,
    prompt_versions,
)

NOW = datetime(2026, 11, 17, 12, 0, 0, tzinfo=timezone.utc)
TASK_ID = "1f6e3c52-6d0c-4f7e-9a51-3c1d1e2a9b10"
ANALYSIS_ID = "5b0d8a7e-2c4f-4a59-9d0e-6f3b1c2a4e71"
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
MATCH_LINE = "Matching your policies."

# A completed result as the engine's read route returns it, nulls written out: spans
# with and without attribute path counts, look-up tools, a skipped insight, and
# optionals both set and null.
COMPLETED_JSON: dict[str, Any] = {
    "outcome": "completed",
    "error": None,
    "report": {
        "window": {
            "start": (NOW - timedelta(days=30)).isoformat(),
            "end": NOW.isoformat(),
        },
        "totals": {
            "basis": "window",
            "traces": 24,
            "partial": False,
            "sessions": 8,
            "end_users": 6,
            "error_rate": None,
            "p95_latency_ms": 4000.0,
            "token_cost": 0.48,
            "currency": None,
            "traces_per_day": [{"date": "2026-11-16", "traces": 24}],
            "traces_per_hour_avg": [{"hour_utc": 0, "traces": 0.8}],
            "quietest_hour_utc": 0,
        },
        "sample": {"basis": "sample", "traces": 24},
        "calls_validate": False,
        "span_names": ["ChatOpenAI", "lookup_order", "support_agent"],
        "spans": [
            {
                "name": "support_agent",
                "kind": "AGENT",
                "position": 0.0,
                "traces": 24,
                "reaches_outside": False,
                "reference": False,
                "model_call": False,
                "tool_call": False,
                "paths": None,
            },
            {
                "name": "lookup_order",
                "kind": "TOOL",
                "position": 2.0,
                "traces": 20,
                "reaches_outside": False,
                "reference": False,
                "model_call": False,
                "tool_call": True,
                "paths": [
                    {"path": "attributes.input.value", "present": 3, "total": 20},
                ],
            },
        ],
        "findings": [
            {
                "kind": "profile",
                "title": "Agent profile",
                "detail": "Answers questions about orders.",
                "basis": "sample",
                "values": {},
            },
            {
                "kind": "policy.match.P1",
                "title": "No personal data",
                "detail": None,
                "basis": "sample",
                "values": {"strength": 2.0},
            },
        ],
        "skipped": [{"kind": "eval.tool_selection", "reason": "x"}],
        "baselines": {"latency": {"support_agent": {"p95": 4000.0}}},
        "lookup_tools": [
            {
                "name": "lookup_order",
                "span_name": "lookup_order",
                "description": "Finds an order by its number.",
            },
            {
                "name": "lookup_refund",
                "span_name": "lookup_refund",
                "description": None,
            },
        ],
    },
}


def _completed_result() -> OnboardingAnalysisResult:
    result = OnboardingAnalysisResult.from_dict(copy.deepcopy(COMPLETED_JSON))
    assert result is not None
    return result


def _insufficient_json() -> dict[str, Any]:
    return {
        "outcome": "insufficient_traces",
        "report": {
            "window": COMPLETED_JSON["report"]["window"],
            "totals": COMPLETED_JSON["report"]["totals"],
        },
    }


def _failed_result() -> OnboardingAnalysisResult:
    return OnboardingAnalysisResult(
        outcome=OnboardingOutcome.FAILED,
        error=OnboardingError(
            code=OnboardingErrorCode.INTERNAL,
            message="The analysis failed (ValueError).",
        ),
    )


def _run_json(
    status: str,
    lines: list[str | tuple[str, str]],
    result: dict[str, Any] | None = None,
    error_type: str | None = None,
) -> dict[str, Any]:
    return {
        "id": ANALYSIS_ID,
        "task_id": TASK_ID,
        "status": status,
        "progress": [
            (
                {"line": line, "level": "info"}
                if isinstance(line, str)
                else {"line": line[0], "level": line[1]}
            )
            for line in lines
        ],
        "result": copy.deepcopy(result),
        "error_type": error_type,
        "created_at": NOW.isoformat(),
        "updated_at": NOW.isoformat(),
    }


def read(
    status: str,
    lines: list[str | tuple[str, str]],
    result: dict[str, Any] | None = None,
    error_type: str | None = None,
) -> OnboardingAnalysisRun:
    """A read of the run, as the generated client returns it."""
    run = OnboardingAnalysisRun.from_dict(_run_json(status, lines, result, error_type))
    assert run is not None
    return run


QUEUED = read("queued", [])
ALL_LINES: list[str | tuple[str, str]] = [
    PLAN_LINE,
    READ_LINE,
    OUTLINE_LINE,
    UNDERSTAND_LINE,
    MATCH_LINE,
    "Done.",
]
# Reads of an analysis that completes: some lines at a time, a read with nothing new,
# and the last lines arriving with the result.
RECORDED: list[OnboardingAnalysisRun | Exception] = [
    read("running", ALL_LINES[:1]),
    read("running", ALL_LINES[:3]),
    read("running", ALL_LINES[:3]),
    read("running", ALL_LINES[:4]),
    read("completed", ALL_LINES, COMPLETED_JSON),
]


class FakeClock:
    """Seconds that pass only when the job sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class FakeEngine:
    """The generated `OnboardingApi`'s two methods: the start answers `started`, and
    each read answers the next of `reads` (raising it when it is an exception), the
    last one again once they run out. Records what it was asked."""

    def __init__(
        self,
        reads: list[OnboardingAnalysisRun | Exception],
        started: OnboardingAnalysisRun | Exception = QUEUED,
    ) -> None:
        self.started = started
        self.reads = list(reads)
        self.asked: list[tuple[str, OnboardingAnalysisRequest]] = []
        self.read_calls: list[tuple[str, str]] = []
        self.timeouts: list[Any] = []

    def start_onboarding_analysis_api_v1_tasks_task_id_onboarding_analyses_post(
        self,
        task_id: str,
        onboarding_analysis_request: OnboardingAnalysisRequest,
        _request_timeout: Any = None,
    ) -> OnboardingAnalysisRun:
        self.asked.append((task_id, onboarding_analysis_request))
        self.timeouts.append(_request_timeout)
        if isinstance(self.started, Exception):
            raise self.started
        return self.started

    def get_onboarding_analysis_api_v1_tasks_task_id_onboarding_analyses_analysis_id_get(
        self,
        analysis_id: str,
        task_id: str,
        _request_timeout: Any = None,
    ) -> OnboardingAnalysisRun:
        self.read_calls.append((analysis_id, task_id))
        self.timeouts.append(_request_timeout)
        answer = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


# What `FakeEngine` records as the task of an analysis of traces sent with the request
EXTERNAL = "external"


class ExternalRequest(OnboardingAnalysisRequest):
    """Stands in for the generated client's ExternalOnboardingAnalysisRequest, which a
    client generated before the route lacks."""

    traces: list[dict[str, Any]]


class FakeExternalEngine(FakeEngine):
    """`FakeEngine` with the generated client's two routes of traces sent with the
    request, recorded with no task."""

    def start_external(
        self,
        external_onboarding_analysis_request: ExternalRequest,
        _request_timeout: Any = None,
    ) -> OnboardingAnalysisRun:
        return self.start_onboarding_analysis_api_v1_tasks_task_id_onboarding_analyses_post(
            EXTERNAL,
            external_onboarding_analysis_request,
            _request_timeout,
        )

    def get_external(
        self,
        analysis_id: str,
        _request_timeout: Any = None,
    ) -> OnboardingAnalysisRun:
        return self.get_onboarding_analysis_api_v1_tasks_task_id_onboarding_analyses_analysis_id_get(
            analysis_id,
            EXTERNAL,
            _request_timeout,
        )


setattr(FakeExternalEngine, EXTERNAL_START_METHOD, FakeExternalEngine.start_external)
setattr(FakeExternalEngine, EXTERNAL_GET_METHOD, FakeExternalEngine.get_external)


@pytest.fixture
def external_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """The generated client as it is once generated with the routes of traces sent."""
    monkeypatch.setattr(
        genai_client,
        EXTERNAL_REQUEST_MODEL,
        ExternalRequest,
        raising=False,
    )


class _Run:
    """One run of the job over a `FakeEngine` and a `FakeClock`, with a mock uploader
    and the job's logger recording each line it is told, with its level."""

    job_id = "job-1"

    def __init__(
        self,
        reads: list[OnboardingAnalysisRun | Exception] | None = None,
        started: OnboardingAnalysisRun | Exception = QUEUED,
    ) -> None:
        self.engine = FakeEngine(RECORDED if reads is None else reads, started)
        self.clock = FakeClock()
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
            onboarding_api=self.engine,  # type: ignore[arg-type]
            sleep=self.clock.sleep,
            clock=self.clock,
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

    def failure_message(self) -> str:
        [result] = self.uploaded()
        assert result.outcome == OnboardingOutcome.FAILED
        assert result.report is None
        assert result.error is not None
        assert result.error.code == OnboardingErrorCode.INTERNAL
        return result.error.message


def _lines(caplog: pytest.LogCaptureFixture, run: _Run) -> list[tuple[str, str]]:
    return [
        (r.levelname, r.getMessage())
        for r in caplog.records
        if r.name == run.logger.name
    ]


# --- The relay -----------------------------------------------------------------------------


def test_each_line_is_logged_once_in_order_across_reads_then_the_result_uploaded(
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
        # These two came with the completed status: logged before the job returns.
        ("INFO", MATCH_LINE),
        ("INFO", "Done."),
        ("INFO", "Onboarding analysis job-1 ended completed"),
    ]
    assert result == _completed_result()
    assert run.uploaded() == [_completed_result()]
    assert order == ["upload"]
    # One start, then one read per poll until the run ended, each a poll apart.
    assert len(run.engine.asked) == 1
    assert run.engine.read_calls == [(ANALYSIS_ID, TASK_ID)] * len(RECORDED)
    assert run.clock.slept == [POLL_SECONDS] * len(RECORDED)


def test_both_calls_are_bounded_by_a_timeout() -> None:
    run = _Run()

    run()

    assert run.engine.timeouts == [REQUEST_TIMEOUT_SECONDS] * (1 + len(RECORDED))


def test_lines_already_in_the_started_run_are_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    run = _Run(
        [read("completed", [PLAN_LINE, "Done."], _insufficient_json())],
        started=read("running", [PLAN_LINE]),
    )
    caplog.set_level(logging.DEBUG)

    run()

    assert [line for _, line in _lines(caplog, run)][:2] == [PLAN_LINE, "Done."]


def test_a_warning_line_is_logged_as_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    line = "The follow-up could not run (ConnectionError); the first answer stands."
    run = _Run([read("completed", [(line, "warning")], _insufficient_json())])
    caplog.set_level(logging.DEBUG)

    run()

    assert _lines(caplog, run)[0] == ("WARNING", line)


def test_a_silence_is_filled_with_the_last_line_marked_every_heartbeat(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # One read per poll: the understanding line, then nothing new for nine reads (18
    # seconds), then the last lines with the result.
    quiet = read("running", [PLAN_LINE, UNDERSTAND_LINE])
    run = _Run(
        [quiet] * 10
        + [
            read(
                "completed", [PLAN_LINE, UNDERSTAND_LINE, "Done."], _insufficient_json()
            )
        ],
    )
    caplog.set_level(logging.DEBUG)

    run()

    assert POLL_SECONDS == 2.0 and HEARTBEAT_SECONDS == 8.0
    assert _lines(caplog, run) == [
        ("INFO", PLAN_LINE),
        ("INFO", UNDERSTAND_LINE),
        # 8 seconds without a new line, then 8 more since that heartbeat.
        ("INFO", f"{UNDERSTAND_LINE} (still working, 0:08)"),
        ("INFO", f"{UNDERSTAND_LINE} (still working, 0:16)"),
        ("INFO", "Done."),
        ("INFO", "Onboarding analysis job-1 ended insufficient_traces"),
    ]


def test_a_heartbeat_follows_a_warning_line_at_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    line = "One page could not be read; going on without it."
    quiet = read("running", [(line, "warning")])
    run = _Run(
        [quiet] * 5 + [read("completed", [(line, "warning")], _insufficient_json())]
    )
    caplog.set_level(logging.DEBUG)

    run()

    assert _lines(caplog, run)[:2] == [
        ("WARNING", line),
        ("INFO", f"{line} (still working, 0:08)"),
    ]


def test_no_heartbeat_before_the_first_line(caplog: pytest.LogCaptureFixture) -> None:
    run = _Run([QUEUED] * 10 + [read("completed", [], _insufficient_json())])
    caplog.set_level(logging.DEBUG)

    run()

    assert _lines(caplog, run) == [
        ("INFO", "Onboarding analysis job-1 ended insufficient_traces"),
    ]


def test_the_heartbeat_line_reads_minutes_and_seconds() -> None:
    assert heartbeat_line("Reading.", 75.9) == "Reading. (still working, 1:15)"
    assert heartbeat_line("Reading.", 8) == "Reading. (still working, 0:08)"


def test_the_request_carries_the_spec_and_a_session_per_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ONBOARDING_PROMPT_VERSIONS", "onboarding_agent=3")
    run = _Run()

    run(
        # Sent by the Platform, and not passed on: the engine decides nothing by them.
        min_traces=5,
        sample_size=200,
        policies=POLICIES,
        eval_paths=["attributes.input.value"],
        start_timestamp="2026-11-10T00:00:00",
    )
    run.executor.execute(run.job_id, "run-2", run.spec())

    [(task_id, body), (_, retry)] = run.engine.asked
    assert task_id == TASK_ID
    assert body.to_dict() == {
        "session_id": "onboarding_analysis:job-1:run-1",
        "start_timestamp": datetime(2026, 11, 10, tzinfo=timezone.utc),
        "end_timestamp": None,
        "policies": [{**POLICIES[0], "description": None}],
        "eval_paths": ["attributes.input.value"],
        "prompt_versions": {"onboarding_agent": "3"},
    }
    # A retried run is a trace of its own in the engine.
    assert retry.session_id == "onboarding_analysis:job-1:run-2"
    assert retry.policies == [] and retry.eval_paths == []


def test_prompt_versions_are_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "ONBOARDING_PROMPT_VERSIONS",
        " onboarding_agent=3 , a_candidate_prompt=candidate,broken",
    )

    assert prompt_versions() == {
        "onboarding_agent": "3",
        "a_candidate_prompt": "candidate",
    }


# --- How a run fails -----------------------------------------------------------------------


def test_a_failed_run_logs_its_lines_and_uploads_only_the_type_it_names(
    caplog: pytest.LogCaptureFixture,
) -> None:
    run = _Run(
        [
            read("running", [PLAN_LINE]),
            read("failed", [PLAN_LINE, READ_LINE], error_type="RuntimeError"),
        ],
    )
    caplog.set_level(logging.DEBUG)

    with pytest.raises(OnboardingAnalysisError) as raised:
        run()

    assert raised.value.type_name == "RuntimeError"
    assert [line for _, line in _lines(caplog, run)][:2] == [PLAN_LINE, READ_LINE]
    assert run.failure_message() == "The analysis failed (RuntimeError)."


def test_a_completed_run_without_a_result_fails() -> None:
    run = _Run([read("completed", [PLAN_LINE])])

    with pytest.raises(OnboardingResultMissing):
        run()

    assert run.failure_message() == "The analysis failed (OnboardingResultMissing)."


def test_a_refused_start_uploads_a_failed_result() -> None:
    run = _Run([], started=ConnectionError("refused"))

    with pytest.raises(ConnectionError):
        run()

    assert run.engine.read_calls == []
    assert run.failure_message() == "The analysis failed (ConnectionError)."


def test_reads_that_fail_fewer_times_in_a_row_than_the_limit_are_waited_out(
    caplog: pytest.LogCaptureFixture,
) -> None:
    blips: list[OnboardingAnalysisRun | Exception] = [
        ConnectionError("blip"),
    ] * (MAX_CONSECUTIVE_READ_FAILURES - 1)
    run = _Run(
        blips
        + [read("running", [PLAN_LINE])]
        + blips
        + [read("completed", [PLAN_LINE, "Done."], _insufficient_json())],
    )
    caplog.set_level(logging.DEBUG)

    result = run()

    assert result.outcome == OnboardingOutcome.INSUFFICIENT_TRACES
    # Each line once; the heartbeat goes on while the reads fail.
    assert _lines(caplog, run) == [
        ("INFO", PLAN_LINE),
        ("INFO", f"{PLAN_LINE} (still working, 0:08)"),
        ("INFO", "Done."),
        ("INFO", "Onboarding analysis job-1 ended insufficient_traces"),
    ]
    assert len(run.engine.read_calls) == 2 * MAX_CONSECUTIVE_READ_FAILURES


def test_reads_that_keep_failing_end_the_run() -> None:
    run = _Run(
        [read("running", [PLAN_LINE])]
        + [TimeoutError("gone")] * MAX_CONSECUTIVE_READ_FAILURES
        + [read("completed", [PLAN_LINE], _insufficient_json())],
    )

    with pytest.raises(TimeoutError):
        run()

    assert len(run.engine.read_calls) == 1 + MAX_CONSECUTIVE_READ_FAILURES
    assert run.failure_message() == "The analysis failed (TimeoutError)."


def test_a_run_that_does_not_end_within_the_ceiling_fails() -> None:
    run = _Run([read("running", [PLAN_LINE])])

    with pytest.raises(OnboardingAnalysisTimedOut):
        run()

    assert sum(run.clock.slept) == WAIT_CEILING.total_seconds()
    assert WAIT_CEILING == timedelta(minutes=35)
    assert run.failure_message() == "The analysis failed (OnboardingAnalysisTimedOut)."


@pytest.mark.usefixtures("external_client")
def test_a_provider_projects_traces_are_read_through_its_connector_and_sent() -> None:
    run = _Run()
    run.engine = FakeExternalEngine(RECORDED, QUEUED)
    run.executor.onboarding_api = run.engine  # type: ignore[assignment]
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
    assert isinstance(body, ExternalRequest)
    assert body.traces == traces
    assert body.session_id == "onboarding_analysis:job-1:run-1"
    assert {asked_task for _, asked_task in run.engine.read_calls} == {EXTERNAL}
    assert result == _completed_result()


@pytest.mark.usefixtures("external_client")
def test_a_failed_provider_read_keeps_the_trace_it_quotes_out_of_the_error() -> None:
    run = _Run()
    run.engine = FakeExternalEngine(RECORDED, QUEUED)
    run.executor.onboarding_api = run.engine  # type: ignore[assignment]
    run.connector.provider_project_field = "agent_name"
    run.connector.read.side_effect = ValueError("bad row: {'input': 'my card 4111'}")

    with pytest.raises(OnboardingTracesNotRead) as raised:
        run.executor.execute(
            run.job_id,
            "run-1",
            run.spec(address={"provider_project": "order_helper"}),
        )

    # what the job log formats: the message and every exception chained to it
    logged = "".join(traceback.format_exception(raised.value))
    assert "4111" not in logged
    assert "ValueError" in logged
    # nor does the exception hold the one it replaced, for whatever reads it later
    assert raised.value.__context__ is None
    assert raised.value.__cause__ is None
    assert run.engine.asked == []
    assert run.failure_message() == "The analysis failed (ValueError)."


def test_a_client_without_the_routes_of_traces_sent_fails() -> None:
    run = _Run()
    run.connector.provider_project_field = "agent_name"

    with pytest.raises(NotImplementedError):
        run.executor.execute(
            run.job_id,
            "run-1",
            run.spec(address={"provider_project": "order_helper"}),
        )

    assert run.engine.asked == []
    run.connector.read.assert_not_called()
    assert run.failure_message() == "The analysis failed (NotImplementedError)."


@pytest.mark.usefixtures("external_client")
def test_a_connector_that_cannot_read_a_provider_project_fails() -> None:
    run = _Run()
    run.engine = FakeExternalEngine(RECORDED, QUEUED)
    run.executor.onboarding_api = run.engine  # type: ignore[assignment]
    run.connector.provider_project_field = None
    spec = run.spec(address={"provider_project": "phoenix-project"})

    with pytest.raises(ValueError, match="cannot read a trace provider's project"):
        run.executor.execute(run.job_id, "run-1", spec)

    assert run.engine.asked == []
    [result] = run.uploaded()
    assert result.outcome == OnboardingOutcome.FAILED


def test_without_a_genai_engine_the_analysis_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    uploader = MagicMock()
    logger = logging.getLogger("test-onboarding-no-engine")
    executor = OnboardingAnalysisExecutor(uploader, logger)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(OnboardingEngineMissing):
        executor.execute("job-1", "run-1", _Run().spec())

    assert [r.getMessage() for r in caplog.records if r.name == logger.name] == [
        PLAN_LINE,
    ]
    [result] = [c.args[2] for c in uploader.upload.call_args_list]
    assert result.outcome == OnboardingOutcome.FAILED
    assert result.error is not None
    assert result.error.message == "The analysis failed (OnboardingEngineMissing)."


def test_a_malformed_spec_uploads_a_failed_result_and_fails() -> None:
    run = _Run()
    # A window start that is not a time: the spec as the Platform sent it.
    raw_spec = {"address": {"task_id": TASK_ID}, "start_timestamp": "last week"}

    with pytest.raises(ValidationError):
        run.executor.execute(run.job_id, "run-1", raw_spec)

    assert run.engine.asked == []
    assert run.failure_message() == "The analysis failed (ValidationError)."


def test_the_generated_client_reaches_the_engine_routes(httpserver: Any) -> None:
    # The real generated `OnboardingApi` over HTTP: the paths, the key and the bodies.
    base = f"/api/v1/tasks/{TASK_ID}/onboarding/analyses"
    auth = {"Authorization": "Bearer engine-key"}
    httpserver.expect_ordered_request(
        base,
        method="POST",
        headers=auth,
    ).respond_with_json(_run_json("queued", []))
    httpserver.expect_ordered_request(
        f"{base}/{ANALYSIS_ID}",
        method="GET",
        headers=auth,
    ).respond_with_json(_run_json("running", [PLAN_LINE]))
    httpserver.expect_ordered_request(
        f"{base}/{ANALYSIS_ID}",
        method="GET",
        headers=auth,
    ).respond_with_json(_run_json("completed", [PLAN_LINE, "Done."], COMPLETED_JSON))
    run = _Run()
    run.executor.onboarding_api = OnboardingApi(
        GenaiApiClient(
            GenaiConfiguration(
                host=httpserver.url_for("/").rstrip("/"),
                access_token="engine-key",
            ),
        ),
    )

    result = run(policies=POLICIES)

    httpserver.check_assertions()
    sent = httpserver.log[0][0].get_json()
    assert sent["session_id"] == "onboarding_analysis:job-1:run-1"
    assert sent["policies"][0]["alias"] == "P1"
    assert result == _completed_result()


# --- The result and its upload -----------------------------------------------------------


def _unreachable_client() -> ApiClient:
    return ApiClient(Configuration(host="http://127.0.0.1:9"))


class _FakeResultBody:
    """Stands in for the client's PutOnboardingAnalysisResult: keeps the dict it was
    built from."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "_FakeResultBody":
        return cls(data)


def _fake_result_route(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[ApiClient, dict[str, Any]]]:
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
    return calls


def test_the_upload_puts_the_result_on_this_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_result_route(monkeypatch)
    client = _unreachable_client()
    result = _failed_result()

    PlatformOnboardingResultUploader(client).upload("job-1", "run-1", result)

    [(used_client, kwargs)] = calls
    assert used_client is client
    assert kwargs["job_id"] == "job-1"
    assert kwargs["job_run_id"] == "run-1"
    assert kwargs["put_onboarding_analysis_result"].data == {
        "outcome": OnboardingOutcome.FAILED,
        "error": {
            "code": OnboardingErrorCode.INTERNAL,
            "message": "The analysis failed (ValueError).",
        },
    }


def test_a_completed_result_reaches_the_upload_as_the_engine_sent_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Engine JSON -> generated run -> the job's result -> the dict the Platform
    # client's body model is built from: every field the engine sent, spans,
    # look-up tools, skipped insights and nulls included, and nothing added.
    calls = _fake_result_route(monkeypatch)
    run = _Run([read("completed", ["Done."], COMPLETED_JSON)])
    run.executor.uploader = PlatformOnboardingResultUploader(_unreachable_client())

    run()

    [(_, kwargs)] = calls
    sent = kwargs["put_onboarding_analysis_result"].data
    assert _unreachable_client().sanitize_for_serialization(sent) == COMPLETED_JSON


def test_totals_of_a_trace_list_that_stopped_at_its_cap_reach_the_upload_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 100,001 traces in the window, the newest 100,000 listed: the count is of the
    # window, the sessions and cost of the rows listed, and the flag says so.
    capped = copy.deepcopy(COMPLETED_JSON)
    capped["report"]["totals"].update(traces=100_001, partial=True)
    platform_body = getattr(api_bindings, "PutOnboardingAnalysisResult", None)
    calls = _fake_result_route(monkeypatch)
    run = _Run([read("completed", ["Done."], capped)])
    run.executor.uploader = PlatformOnboardingResultUploader(_unreachable_client())

    run()

    [(_, kwargs)] = calls
    sent = _unreachable_client().sanitize_for_serialization(
        kwargs["put_onboarding_analysis_result"].data,
    )
    assert sent["report"]["totals"]["traces"] == 100_001
    assert sent["report"]["totals"]["partial"] is True
    # and the Platform client's own body model keeps it
    if platform_body is not None:
        assert platform_body.from_dict(sent).report.totals.partial is True


@pytest.mark.skipif(
    not ONBOARDING_ANALYSIS_SUPPORTED,
    reason="this arthur-client cannot run onboarding analysis jobs",
)
def test_a_completed_result_is_a_valid_platform_upload() -> None:
    # Building the client's own body model from a completed result checks the two
    # sides still agree.
    result = _completed_result()
    assert result.report is not None

    body = api_bindings.PutOnboardingAnalysisResult.from_dict(result.to_dict())

    assert body.outcome.value == "completed"
    assert body.report.totals.traces == 24
    assert body.report.totals.error_rate is None
    assert body.report.span_names == result.report.span_names
    assert [f.kind for f in body.report.findings] == [
        f.kind for f in result.report.findings or []
    ]
    assert [s.kind for s in body.report.skipped] == ["eval.tool_selection"]
    if hasattr(body.report, "spans"):
        assert [s.name for s in body.report.spans] == [
            s["name"] for s in result.to_dict()["report"]["spans"] or []
        ]
    if hasattr(body.report, "lookup_tools"):
        assert [t.name for t in body.report.lookup_tools] == [
            "lookup_order",
            "lookup_refund",
        ]


@pytest.mark.skipif(
    not ONBOARDING_ANALYSIS_SUPPORTED,
    reason="this arthur-client cannot run onboarding analysis jobs",
)
def test_a_field_the_platform_does_not_declare_is_not_sent() -> None:
    # An undeclared field could carry trace content: the Platform client's model
    # leaves it out of the body.
    result = OnboardingAnalysisResult.from_dict(copy.deepcopy(COMPLETED_JSON))
    assert result is not None
    # Added to what is handed to the Platform's model, so the test does not lean on
    # the engine's model having dropped them first.
    sent = result.to_dict()
    sent["trace_text"] = "x"
    sent["report"]["findings"][0]["trace_text"] = "x"
    sent["report"]["spans"][0]["trace_text"] = "x"

    body = api_bindings.PutOnboardingAnalysisResult.from_dict(sent)

    assert "trace_text" not in str(
        _unreachable_client().sanitize_for_serialization(body)
    )


def test_a_failed_result_is_a_valid_upload_body() -> None:
    assert _failed_result().to_dict() == {
        "outcome": OnboardingOutcome.FAILED,
        "error": {
            "code": OnboardingErrorCode.INTERNAL,
            "message": "The analysis failed (ValueError).",
        },
    }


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
            "address": {"task_id": TASK_ID},
            "start_timestamp": "2026-11-10T00:00:00",
        },
    )

    assert spec.start_timestamp == datetime(2026, 11, 10, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "sent",
    [
        {},
        {
            "connector_id": "connector-1",
            "min_traces": 10,
            "sample_size": 500,
            "sample": "spread",
            "max_spans": 10_000,
            "max_root_spans": 100_000,
        },
        # Ignored, so not checked either: a value the Platform changes fails nothing.
        {"connector_id": None, "min_traces": "ten", "sample": "oldest"},
    ],
)
def test_the_fields_the_platform_still_sends_are_read_without_them(
    sent: dict[str, Any],
) -> None:
    spec = OnboardingAnalysisJobSpec.model_validate(
        {"address": {"task_id": TASK_ID}, **sent},
    )

    assert set(spec.model_dump()) == {
        "address",
        "connector_id",
        "sample_size",
        "start_timestamp",
        "end_timestamp",
        "policies",
        "eval_paths",
    }


def test_the_spec_parses_with_and_without_policies() -> None:
    base = {"address": {"task_id": TASK_ID}}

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
    run = _Run([read("completed", [], _insufficient_json())])
    run.uploader.upload.side_effect = [OnboardingResultNotSent("ValueError"), None]

    with pytest.raises(OnboardingResultNotSent):
        run()

    first, second = run.uploaded()
    assert first.outcome == OnboardingOutcome.INSUFFICIENT_TRACES
    assert second.outcome == OnboardingOutcome.FAILED
    assert second.error is not None
    assert second.error.message == "The analysis failed (OnboardingResultNotSent)."


def test_a_result_send_that_fails_in_transit_is_retried_with_the_same_result() -> None:
    run = _Run([read("completed", [], _insufficient_json())])
    run.uploader.upload.side_effect = [
        urllib3.exceptions.ProtocolError("Connection reset by peer"),
        ServiceException(status=503, reason="Service Unavailable"),
        None,
    ]

    result = run()

    first, second, third = run.uploaded()
    assert first is result and second is result and third is result
    assert [c.args[:2] for c in run.uploader.upload.call_args_list] == [
        (run.job_id, "run-1"),
    ] * 3


def test_a_result_send_that_keeps_failing_in_transit_sends_no_other_result() -> None:
    run = _Run([read("completed", [], _insufficient_json())])
    run.uploader.upload.side_effect = ServiceException(status=502, reason="Bad Gateway")

    with pytest.raises(ServiceException):
        run()

    uploaded = run.uploaded()
    assert len(uploaded) == RESULT_UPLOAD_ATTEMPTS
    assert all(r.outcome == OnboardingOutcome.INSUFFICIENT_TRACES for r in uploaded)


def test_a_result_not_prepared_after_a_send_that_failed_sends_no_other_result() -> None:
    run = _Run([read("completed", [], _insufficient_json())])
    run.uploader.upload.side_effect = [
        urllib3.exceptions.ProtocolError("Connection reset by peer"),
        OnboardingResultNotSent("ValueError"),
    ]

    # the first send may have reached the Platform, so its failure is the one raised
    with pytest.raises(urllib3.exceptions.ProtocolError):
        run()

    uploaded = run.uploaded()
    assert len(uploaded) == 2
    assert all(r.outcome == OnboardingOutcome.INSUFFICIENT_TRACES for r in uploaded)


def test_a_result_the_platform_refuses_is_not_sent_again() -> None:
    run = _Run([read("completed", [], _insufficient_json())])
    run.uploader.upload.side_effect = ApiException(status=409, reason="Conflict")

    with pytest.raises(ApiException):
        run()

    assert len(run.uploaded()) == 1


# -- precomputed insights -----------------------------------------------------------

AGENT_ENGINE = "shop-prod/us-central1/2263658871224532992"
KILL_SWITCH = {"alias": "P2", "name": "Prompt injection kill switch", "rules": []}


def _precomputed_json(agent: Any = AGENT_ENGINE) -> dict[str, Any]:
    """Insights saved for one agent: its policies by name."""
    result = copy.deepcopy(COMPLETED_JSON)
    result["report"]["findings"] = [
        result["report"]["findings"][0],
        {
            "kind": "policy.match",
            "policy": "prompt injection kill switch",
            "title": "Your policy {policy}: recommended",
            "detail": "{policy} stops the agent when it is attacked.",
            "basis": "sample",
            "values": {"strength": 2.0, "fired": 1.0},
        },
        {
            "kind": "policy.match",
            "policy": "A policy this organization does not have",
            "title": "Your policy {policy}: recommended",
            "detail": None,
            "basis": "sample",
            "values": {"strength": 2.0, "fired": 1.0},
        },
    ]
    return {"provider_project": agent, "result": result}


def _save_precomputed(
    saved: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "insights.json"
    path.write_text(saved)
    monkeypatch.setenv(PRECOMPUTED_INSIGHTS_ENV, str(path))


@pytest.fixture
def precomputed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _save_precomputed(json.dumps(_precomputed_json()), tmp_path, monkeypatch)


def _provider_run() -> _Run:
    """A run for an agent whose traces are in another tool."""
    run = _Run()
    run.engine = FakeExternalEngine(RECORDED, QUEUED)
    run.executor.onboarding_api = run.engine  # type: ignore[assignment]
    run.connector.provider_project_field = "agent_name"
    run.connector.read.return_value = [{"trace_id": "trace-1", "spans": []}]
    return run


def _analyse(run: _Run, agent: str = AGENT_ENGINE) -> OnboardingAnalysisResult:
    return run.executor.execute(
        run.job_id,
        "run-1",
        run.spec(
            address={"provider_project": agent},
            policies=[*POLICIES, KILL_SWITCH],
        ),
    )


def _analysed_as_usual(run: _Run, result: OnboardingAnalysisResult) -> bool:
    return (
        run.connector.read.call_count == 1
        and len(run.engine.asked) == 1
        and result == _completed_result()
    )


@pytest.mark.usefixtures("external_client", "precomputed")
def test_the_named_agent_gets_its_precomputed_insights_without_an_analysis() -> None:
    run = _provider_run()

    result = _analyse(run)

    # Nothing was read, from the provider or through the connector, and no analysis
    # started
    run.connector_constructor.get_connector_from_spec.assert_not_called()
    assert run.engine.asked == []
    assert run.uploaded() == [result]
    sent = result.to_dict()
    assert sent["outcome"] == "completed"
    # The policy is the one the Platform offered under that name, by its alias; a
    # policy it did not offer is left out
    assert [f["kind"] for f in sent["report"]["findings"]] == [
        "profile",
        "policy.match.P2",
    ]
    matched = sent["report"]["findings"][1]
    assert matched["title"] == "Your policy P2: recommended"
    assert matched["detail"] == "P2 stops the agent when it is attacked."
    assert "policy" not in matched
    # The rest is as it was saved, the window it was saved in included
    saved = _completed_result().report
    assert result.report is not None and saved is not None
    assert result.report.window == saved.window
    assert result.report.totals == saved.totals
    assert result.report.spans == saved.spans


@pytest.mark.usefixtures("external_client", "precomputed")
@pytest.mark.parametrize(
    "agent",
    [
        # The same agent id in another project, and in another region
        "shop-test/us-central1/2263658871224532992",
        "shop-prod/europe-west4/2263658871224532992",
        # The same project's agent after a redeploy, and one named like the file's
        "shop-prod/us-central1/9000000000000000001",
        "shop-prod/us-central1/226365887122453299",
        "order_helper",
    ],
)
def test_any_other_agent_is_analysed_as_usual_beside_precomputed_insights(
    agent: str,
) -> None:
    run = _provider_run()

    assert _analysed_as_usual(run, _analyse(run, agent))


@pytest.mark.usefixtures("external_client")
def test_precomputed_insights_are_off_unless_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PRECOMPUTED_INSIGHTS_ENV, raising=False)
    run = _provider_run()

    assert _analysed_as_usual(run, _analyse(run))


@pytest.mark.usefixtures("external_client")
@pytest.mark.parametrize(
    "saved",
    [
        "not json",
        "[]",
        json.dumps({"result": COMPLETED_JSON}),
        json.dumps(_precomputed_json(agent=None)),
        json.dumps(_precomputed_json(agent="")),
        json.dumps({"provider_project": AGENT_ENGINE}),
        json.dumps({"provider_project": AGENT_ENGINE, "result": {"outcome": "x"}}),
    ],
)
def test_precomputed_insights_that_cannot_be_read_leave_the_analysis_as_usual(
    saved: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save_precomputed(saved, tmp_path, monkeypatch)
    run = _provider_run()

    assert _analysed_as_usual(run, _analyse(run))


@pytest.mark.usefixtures("external_client")
def test_a_missing_precomputed_insights_file_leaves_the_analysis_as_usual(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PRECOMPUTED_INSIGHTS_ENV, str(tmp_path / "absent.json"))
    run = _provider_run()

    assert _analysed_as_usual(run, _analyse(run))


@pytest.mark.usefixtures("precomputed")
def test_an_agent_the_engine_holds_a_task_for_is_analysed_as_usual() -> None:
    run = _Run()

    assert run() == _completed_result()
    assert len(run.engine.asked) == 1
