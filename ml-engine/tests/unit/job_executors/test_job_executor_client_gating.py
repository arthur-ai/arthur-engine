"""JobExecutor with an arthur-client that predates TEST_DISCOVERY_SOURCE.

The test-connection executor needs models only a newer client has. With an older one,
every other job kind must dispatch exactly as before, and a test-connection job must
fail with a message that says what to upgrade -- not take the module down at import.
"""

import contextlib
import logging
from typing import Any, Iterator
from unittest.mock import MagicMock

import pytest
from arthur_client.api_bindings import JobKind, JobState

import job_executor
from arthur_client_support import (
    APPLY_TASK_EVALS_JOB_KIND,
    APPLY_TASK_EVALS_UNSUPPORTED_MESSAGE,
    ONBOARDING_ANALYSIS_JOB_KIND,
    ONBOARDING_ANALYSIS_UNSUPPORTED_MESSAGE,
    TEST_DISCOVERY_SOURCE_JOB_KIND,
    TEST_DISCOVERY_SOURCE_UNSUPPORTED_MESSAGE,
)
from job_executors.onboarding_analysis_executor import OnboardingAnalysisFailed


@pytest.fixture
def unsupported_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[job_executor.JobExecutor, MagicMock, MagicMock]]:
    monkeypatch.setattr(job_executor, "TEST_DISCOVERY_SOURCE_SUPPORTED", False)
    monkeypatch.setattr(
        job_executor,
        "ExportContextedLogger",
        lambda *args, **kwargs: contextlib.nullcontext(),
    )
    monkeypatch.setattr(job_executor, "ScopeJobLogExporter", MagicMock())
    monkeypatch.setattr(job_executor, "ConnectorConstructor", MagicMock())
    list_datasets = MagicMock()
    monkeypatch.setattr(job_executor, "ListDatasetsExecutor", list_datasets)

    executor = job_executor.JobExecutor.__new__(job_executor.JobExecutor)
    executor.jobs_client = MagicMock()
    executor.connectors_client = MagicMock()
    executor.datasets_client = MagicMock()
    executor.discovery_sources_client = MagicMock()
    executor.logger = logging.getLogger("test-job-executor-client-gating")
    errors = MagicMock()
    monkeypatch.setattr(executor.logger, "error", errors)
    yield executor, list_datasets, errors


def _run_job_of_kind(executor: job_executor.JobExecutor, kind: Any) -> JobState:
    job = MagicMock()
    job.id = "job"
    job.kind = kind
    executor.jobs_client.get_job_with_http_info.return_value.data = job  # type: ignore[attr-defined]
    job_run = MagicMock()
    job_run.id = "run"
    job_run.job_id = "job"
    return executor.execute(job_run)


def test_other_job_kinds_dispatch_without_test_connection_support(
    unsupported_executor: tuple[job_executor.JobExecutor, MagicMock, MagicMock],
) -> None:
    executor, list_datasets, errors = unsupported_executor

    assert _run_job_of_kind(executor, JobKind.LIST_DATASETS) == JobState.COMPLETED
    list_datasets.return_value.execute.assert_called_once()
    errors.assert_not_called()


def test_a_test_connection_job_names_the_client_to_upgrade(
    unsupported_executor: tuple[job_executor.JobExecutor, MagicMock, MagicMock],
) -> None:
    executor, list_datasets, errors = unsupported_executor

    state = _run_job_of_kind(executor, TEST_DISCOVERY_SOURCE_JOB_KIND)

    assert state == JobState.FAILED
    list_datasets.assert_not_called()
    raised = errors.call_args.kwargs["exc_info"]
    assert isinstance(raised, NotImplementedError)
    assert str(raised) == TEST_DISCOVERY_SOURCE_UNSUPPORTED_MESSAGE
    assert "upgrade arthur-client" in str(raised)


def test_an_onboarding_failure_reaches_the_job_log_by_type_only(
    unsupported_executor: tuple[job_executor.JobExecutor, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    executor, _, errors = unsupported_executor
    monkeypatch.setattr(job_executor, "ONBOARDING_ANALYSIS_SUPPORTED", True)
    for name in (
        "PlatformOnboardingResultUploader",
        "JobSpecRawParser",
    ):
        monkeypatch.setattr(job_executor, name, MagicMock())
    onboarding = MagicMock()
    onboarding.return_value.execute.side_effect = ValueError("user jo@example.com said")
    monkeypatch.setattr(job_executor, "OnboardingAnalysisExecutor", onboarding)
    executor.jobs_client.api_client = MagicMock()  # type: ignore[attr-defined]
    executor._onboarding_engine_client = MagicMock(return_value=None)  # type: ignore[method-assign]

    with caplog.at_level(logging.ERROR, logger=job_executor.engine_logger.name):
        state = _run_job_of_kind(executor, ONBOARDING_ANALYSIS_JOB_KIND)

    assert state == JobState.FAILED
    # The job's logger, whose errors go to the Platform, sees the type only.
    raised = errors.call_args.kwargs["exc_info"]
    assert isinstance(raised, OnboardingAnalysisFailed)
    assert str(raised) == "ValueError"
    assert raised.__suppress_context__
    assert "jo@example.com" not in str(raised)
    # The engine's own log keeps the original.
    assert "jo@example.com" in caplog.text


def test_an_onboarding_analysis_job_names_the_client_to_upgrade(
    unsupported_executor: tuple[job_executor.JobExecutor, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor, list_datasets, errors = unsupported_executor
    monkeypatch.setattr(job_executor, "ONBOARDING_ANALYSIS_SUPPORTED", False)
    onboarding = MagicMock()
    monkeypatch.setattr(job_executor, "OnboardingAnalysisExecutor", onboarding)

    state = _run_job_of_kind(executor, ONBOARDING_ANALYSIS_JOB_KIND)

    assert state == JobState.FAILED
    onboarding.assert_not_called()
    raised = errors.call_args.kwargs["exc_info"]
    assert isinstance(raised, NotImplementedError)
    assert str(raised) == ONBOARDING_ANALYSIS_UNSUPPORTED_MESSAGE


def test_an_apply_task_evals_job_names_the_client_to_upgrade(
    unsupported_executor: tuple[job_executor.JobExecutor, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor, _, errors = unsupported_executor
    monkeypatch.setattr(job_executor, "APPLY_TASK_EVALS_SUPPORTED", False)
    applier = MagicMock()
    monkeypatch.setattr(job_executor, "ApplyTaskEvalsJobExecutor", applier)

    state = _run_job_of_kind(executor, APPLY_TASK_EVALS_JOB_KIND)

    assert state == JobState.FAILED
    applier.assert_not_called()
    raised = errors.call_args.kwargs["exc_info"]
    assert isinstance(raised, NotImplementedError)
    assert str(raised) == APPLY_TASK_EVALS_UNSUPPORTED_MESSAGE


def test_an_apply_task_evals_job_runs_its_executor_on_the_raw_spec(
    unsupported_executor: tuple[job_executor.JobExecutor, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor, _, errors = unsupported_executor
    monkeypatch.setattr(job_executor, "APPLY_TASK_EVALS_SUPPORTED", True)
    applier = MagicMock()
    monkeypatch.setattr(job_executor, "ApplyTaskEvalsJobExecutor", applier)
    executor.models_client = MagicMock()
    executor.tasks_client = MagicMock()
    executor.jobs_client.get_job_with_http_info.return_value.raw_data = (  # type: ignore[attr-defined]
        b'{"job_spec": {"job_type": "apply_task_evals", "scope_model_id": "m"}}'
    )

    state = _run_job_of_kind(executor, APPLY_TASK_EVALS_JOB_KIND)

    assert state == JobState.COMPLETED
    errors.assert_not_called()
    applier.return_value.execute.assert_called_once_with(
        {"job_type": "apply_task_evals", "scope_model_id": "m"},
    )


def test_each_run_of_an_onboarding_job_is_its_own_engine_session(
    unsupported_executor: tuple[job_executor.JobExecutor, MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor, _, _ = unsupported_executor
    settings = job_executor.Config.settings
    monkeypatch.setattr(settings, "GENAI_ENGINE_INTERNAL_HOST", "http://engine")
    monkeypatch.setattr(settings, "GENAI_ENGINE_INTERNAL_API_KEY", "key")

    first = executor._onboarding_engine_client("job", "run-1")
    retry = executor._onboarding_engine_client("job", "run-2")

    # A retried run's prompt calls are a trace of their own, not added to the first's.
    assert first is not None and retry is not None
    assert first.session_id != retry.session_id
    assert "job" in str(first.session_id)
