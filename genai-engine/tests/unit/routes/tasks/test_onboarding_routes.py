import logging
import random
from typing import Any, Callable
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from db_models.onboarding_models import DatabaseOnboardingAnalysis
from db_models.telemetry_models import DatabaseSpan, DatabaseTraceMetadata
from schemas.onboarding_schemas import (
    EXTERNAL_TRACES_MAX,
    OnboardingAnalysisRequest,
)
from services.onboarding.analysis_executor import OnboardingAnalysisExecutor
from services.onboarding.analysis_service import OnboardingAnalysisService
from services.onboarding.result import PLAN_LINE
from tests.clients.base_test_client import (
    GenaiEngineTestClientBase,
    override_get_db_session,
)
from tests.unit.routes.conftest import setup_db_session_context_mock
from utils import constants

EXECUTE_ASYNC = (
    "services.onboarding.analysis_executor.OnboardingAnalysisExecutor"
    ".execute_analysis_async"
)
SESSION_CONTEXT = "services.onboarding.analysis_executor.db_session_context"


def _analyses_path(task_id: str) -> str:
    return f"/api/v1/tasks/{task_id}/onboarding/analyses"


def _analysis_path(task_id: str, analysis_id: str) -> str:
    return f"{_analyses_path(task_id)}/{analysis_id}"


def _delete_trace(session_id: str) -> None:
    db_session = override_get_db_session()
    try:
        trace_ids = {
            s.trace_id
            for s in db_session.query(DatabaseSpan).filter(
                DatabaseSpan.session_id == session_id,
            )
        }
        db_session.query(DatabaseSpan).filter(
            DatabaseSpan.trace_id.in_(trace_ids),
        ).delete(synchronize_session=False)
        db_session.query(DatabaseTraceMetadata).filter(
            DatabaseTraceMetadata.trace_id.in_(trace_ids),
        ).delete(synchronize_session=False)
        db_session.commit()
    finally:
        db_session.close()


def _delete_analysis(analysis_id: str) -> None:
    """An analysis of traces sent has no task whose delete would remove it."""
    db_session = override_get_db_session()
    try:
        db_session.query(DatabaseOnboardingAnalysis).filter(
            DatabaseOnboardingAnalysis.id == analysis_id,
        ).delete(synchronize_session=False)
        db_session.commit()
    finally:
        db_session.close()


def _run_now(
    self: OnboardingAnalysisExecutor,
    analysis_id: str,
    request: OnboardingAnalysisRequest,
) -> None:
    # Run the analysis synchronously so there's no background thread race
    self._execute_analysis(analysis_id, request)


def _create_task(client: GenaiEngineTestClientBase) -> Any:
    status_code, task = client.create_task(
        f"onboarding_task_{random.random()}",
        is_agentic=True,
    )
    assert status_code == 200
    return task


@pytest.mark.unit_tests
@patch(SESSION_CONTEXT)
@patch(EXECUTE_ASYNC, autospec=True)
def test_an_analysis_is_queued_then_running_with_its_lines_then_completed(
    mock_execute_async: MagicMock,
    mock_db_session_context: MagicMock,
    client: GenaiEngineTestClientBase,
) -> None:
    setup_db_session_context_mock(mock_db_session_context)
    task = _create_task(client)
    session_id = f"onboarding_analysis:{uuid4()}"
    try:
        response = client.base_client.post(
            _analyses_path(task.id),
            json={"session_id": session_id},
            headers=client.authorized_user_api_key_headers,
        )

        assert response.status_code == 200
        started = response.json()
        assert started["task_id"] == task.id
        assert started["status"] == "queued"
        assert started["result"] is None
        assert started["error_type"] is None
        analysis_id = started["id"]
        [(executor, called_id, request)] = [
            c.args for c in mock_execute_async.call_args_list
        ]
        assert called_id == analysis_id
        assert request.session_id == session_id

        response = client.base_client.get(
            _analysis_path(task.id, analysis_id),
            headers=client.authorized_user_api_key_headers,
        )
        assert response.status_code == 200
        assert response.json()["status"] == "queued"

        # Read the analysis through the route as it says its first line.
        seen: list[dict[str, Any]] = []
        real_analysis = OnboardingAnalysisService.analysis

        def observed(
            service: OnboardingAnalysisService,
            request: OnboardingAnalysisRequest,
            logger: logging.Logger,
        ) -> Any:
            class Read(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    if not seen:
                        seen.append(
                            client.base_client.get(
                                _analysis_path(task.id, analysis_id),
                                headers=client.authorized_user_api_key_headers,
                            ).json(),
                        )

            # After the handler that stores the line.
            logger.addHandler(Read())
            return real_analysis(service, request, logger)

        with patch.object(OnboardingAnalysisService, "analysis", observed):
            executor._execute_analysis(analysis_id, request)

        [running] = seen
        assert running["status"] == "running"
        assert running["progress"] == [{"line": PLAN_LINE, "level": "info"}]
        assert running["result"] is None
        assert running["finished_at"] is None

        response = client.base_client.get(
            _analysis_path(task.id, analysis_id),
            headers=client.authorized_user_api_key_headers,
        )
        assert response.status_code == 200
        completed = response.json()
        assert completed["status"] == "completed"
        assert completed["progress"][0] == {"line": PLAN_LINE, "level": "info"}
        assert completed["progress"][-1] == {
            "line": "Found no traces from the last 365 days.",
            "level": "info",
        }
        assert completed["error_type"] is None
        assert completed["finished_at"] is not None
        result = completed["result"]
        assert result["outcome"] == "insufficient_traces"
        assert result["error"] is None
        assert result["report"]["totals"]["traces"] == 0
    finally:
        _delete_trace(session_id)
        client.delete_task(task.id)


@pytest.mark.unit_tests
@patch(SESSION_CONTEXT)
@patch(EXECUTE_ASYNC, autospec=True)
def test_a_failed_analysis_names_only_the_type_of_its_error(
    mock_execute_async: MagicMock,
    mock_db_session_context: MagicMock,
    client: GenaiEngineTestClientBase,
    caplog: pytest.LogCaptureFixture,
) -> None:
    setup_db_session_context_mock(mock_db_session_context)
    mock_execute_async.side_effect = _run_now
    task = _create_task(client)
    session_id = f"onboarding_analysis:{uuid4()}"
    try:
        with patch(
            "services.onboarding.analysis_service.TraceRead.of",
            side_effect=RuntimeError("customer text from a trace"),
        ):
            response = client.base_client.post(
                _analyses_path(task.id),
                json={"session_id": session_id},
                headers=client.authorized_user_api_key_headers,
            )
        assert response.status_code == 200

        response = client.base_client.get(
            _analysis_path(task.id, response.json()["id"]),
            headers=client.authorized_user_api_key_headers,
        )

        assert response.status_code == 200
        failed = response.json()
        assert failed["status"] == "failed"
        assert failed["error_type"] == "RuntimeError"
        assert failed["result"] is None
        assert failed["finished_at"] is not None
        assert "customer text" not in response.text
        # Nor in the engine's own log.
        assert f"{failed['id']} failed (RuntimeError)" in caplog.text
        assert "customer text" not in caplog.text
    finally:
        _delete_trace(session_id)
        client.delete_task(task.id)


@pytest.mark.unit_tests
def test_an_analysis_that_does_not_exist_is_not_found(
    client: GenaiEngineTestClientBase,
) -> None:
    task = _create_task(client)
    try:
        response = client.base_client.get(
            _analysis_path(task.id, str(uuid4())),
            headers=client.authorized_user_api_key_headers,
        )

        assert response.status_code == 404
    finally:
        client.delete_task(task.id)


@pytest.mark.unit_tests
@patch(EXECUTE_ASYNC, autospec=True)
def test_an_analysis_of_another_task_is_not_found(
    mock_execute_async: MagicMock,
    client: GenaiEngineTestClientBase,
) -> None:
    task = _create_task(client)
    other = _create_task(client)
    try:
        response = client.base_client.post(
            _analyses_path(task.id),
            json={},
            headers=client.authorized_user_api_key_headers,
        )
        assert response.status_code == 200
        analysis_id = response.json()["id"]

        response = client.base_client.get(
            _analysis_path(other.id, analysis_id),
            headers=client.authorized_user_api_key_headers,
        )
        assert response.status_code == 404

        response = client.base_client.get(
            _analysis_path(task.id, analysis_id),
            headers=client.authorized_user_api_key_headers,
        )
        assert response.status_code == 200
    finally:
        client.delete_task(task.id)
        client.delete_task(other.id)


@pytest.mark.unit_tests
def test_an_analysis_needs_a_caller_who_signed_in(
    client: GenaiEngineTestClientBase,
) -> None:
    task_id = str(uuid4())

    response = client.base_client.post(_analyses_path(task_id), json={})
    assert response.status_code == 401

    response = client.base_client.get(_analysis_path(task_id, str(uuid4())))
    assert response.status_code == 401


@pytest.mark.unit_tests
@patch(EXECUTE_ASYNC, autospec=True)
def test_an_analysis_of_traces_sent_needs_an_admin_who_signed_in(
    mock_execute_async: MagicMock,
    client: GenaiEngineTestClientBase,
    role_api_key_headers: Callable[[str], dict[str, str]],
) -> None:
    body = {"session_id": "onboarding_analysis:external", "traces": []}
    run_path = f"/api/v1/onboarding/analyses/external/{uuid4()}"

    response = client.base_client.post(
        "/api/v1/onboarding/analyses/external", json=body
    )
    assert response.status_code == 401
    response = client.base_client.get(run_path)
    assert response.status_code == 401

    # A key without an admin role cannot send traces to analyse, nor read a run.
    headers = role_api_key_headers(constants.VALIDATION_USER)
    response = client.base_client.post(
        "/api/v1/onboarding/analyses/external",
        json=body,
        headers=headers,
    )
    assert response.status_code == 403
    response = client.base_client.get(run_path, headers=headers)
    assert response.status_code == 403

    mock_execute_async.assert_not_called()


@pytest.mark.unit_tests
def test_an_analysis_of_a_task_that_does_not_exist_is_not_found(
    client: GenaiEngineTestClientBase,
) -> None:
    task_id = str(uuid4())

    response = client.base_client.post(
        _analyses_path(task_id),
        json={},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 404

    response = client.base_client.get(
        _analysis_path(task_id, str(uuid4())),
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 404


@pytest.mark.unit_tests
def test_an_analysis_refuses_a_request_it_does_not_know(
    client: GenaiEngineTestClientBase,
) -> None:
    task = _create_task(client)
    try:
        response = client.base_client.post(
            _analyses_path(task.id),
            json={"session_id": "x" * 129},
            headers=client.authorized_user_api_key_headers,
        )

        assert response.status_code == 400
    finally:
        client.delete_task(task.id)


@pytest.mark.unit_tests
@patch(EXECUTE_ASYNC, autospec=True)
def test_an_analysis_of_traces_sent_is_queued_without_a_task(
    mock_execute_async: MagicMock,
    client: GenaiEngineTestClientBase,
) -> None:
    traces = [
        {"trace_id": "trace-1", "start_time": "2026-12-08T12:00:00Z", "spans": []}
    ]
    response = client.base_client.post(
        "/api/v1/onboarding/analyses/external",
        json={"session_id": "onboarding_analysis:external", "traces": traces},
        headers=client.authorized_user_api_key_headers,
    )

    assert response.status_code == 200
    started = response.json()
    try:
        assert started["task_id"] is None
        assert started["status"] == "queued"
        [(executor, called_id, request)] = [
            c.args for c in mock_execute_async.call_args_list
        ]
        assert called_id == started["id"]
        assert executor.task is None
        assert executor.traces == traces
        assert request.session_id == "onboarding_analysis:external"
        assert not hasattr(request, "traces")

        response = client.base_client.get(
            f"/api/v1/onboarding/analyses/external/{started['id']}",
            headers=client.authorized_user_api_key_headers,
        )
        assert response.status_code == 200
        assert response.json()["status"] == "queued"

        task = _create_task(client)
        try:
            # A task's route does not read an analysis of traces sent, nor the other
            # way.
            response = client.base_client.get(
                _analysis_path(task.id, started["id"]),
                headers=client.authorized_user_api_key_headers,
            )
            assert response.status_code == 404
        finally:
            client.delete_task(task.id)
    finally:
        _delete_analysis(started["id"])


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "start, end",
    [
        ("2026-12-08T00:00:00Z", "2026-12-01T00:00:00Z"),
        ("2026-12-08T00:00:00Z", "2026-12-08T00:00:00Z"),
        # A timestamp without an offset is read as UTC before the two are compared.
        ("2026-12-08T00:00:00", "2026-12-07T23:00:00+00:00"),
    ],
)
@patch(EXECUTE_ASYNC, autospec=True)
def test_an_analysis_refuses_a_window_that_ends_before_it_starts(
    mock_execute_async: MagicMock,
    client: GenaiEngineTestClientBase,
    start: str,
    end: str,
) -> None:
    window = {"start_timestamp": start, "end_timestamp": end}
    task = _create_task(client)
    try:
        response = client.base_client.post(
            _analyses_path(task.id),
            json=window,
            headers=client.authorized_user_api_key_headers,
        )

        assert response.status_code == 400
        assert "start_timestamp must be before end_timestamp" in response.text
    finally:
        client.delete_task(task.id)

    response = client.base_client.post(
        "/api/v1/onboarding/analyses/external",
        json={**window, "traces": []},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 400
    mock_execute_async.assert_not_called()


@pytest.mark.unit_tests
def test_a_window_with_one_end_given_is_not_checked_against_the_other() -> None:
    assert OnboardingAnalysisRequest(start_timestamp="2026-12-08T00:00:00Z")
    assert OnboardingAnalysisRequest(end_timestamp="2026-12-08T00:00:00Z")


@pytest.mark.unit_tests
@patch(EXECUTE_ASYNC, autospec=True)
def test_an_analysis_of_traces_sent_refuses_more_than_the_ml_engine_sends(
    mock_execute_async: MagicMock,
    client: GenaiEngineTestClientBase,
) -> None:
    def traces(n: int) -> list[dict[str, Any]]:
        return [
            {
                "trace_id": f"trace-{i}",
                "start_time": "2026-12-08T12:00:00Z",
                "spans": [],
            }
            for i in range(n)
        ]

    response = client.base_client.post(
        "/api/v1/onboarding/analyses/external",
        json={"traces": traces(EXTERNAL_TRACES_MAX + 1)},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 400
    mock_execute_async.assert_not_called()

    response = client.base_client.post(
        "/api/v1/onboarding/analyses/external",
        json={"traces": traces(EXTERNAL_TRACES_MAX)},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 200
    try:
        assert len(mock_execute_async.call_args_list[0].args[0].traces) == 500
    finally:
        _delete_analysis(response.json()["id"])
