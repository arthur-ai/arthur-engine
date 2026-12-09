import json
import random
from uuid import uuid4

import pytest

from db_models.telemetry_models import DatabaseSpan, DatabaseTraceMetadata
from services.onboarding.result import PLAN_LINE
from tests.clients.base_test_client import (
    GenaiEngineTestClientBase,
    override_get_db_session,
)


def _analysis_path(task_id: str) -> str:
    return f"/api/v1/tasks/{task_id}/onboarding/analysis"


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


@pytest.mark.unit_tests
def test_an_analysis_of_a_task_with_no_traces_streams_its_lines_then_its_result(
    client: GenaiEngineTestClientBase,
) -> None:
    status_code, task = client.create_task(
        f"onboarding_task_{random.random()}",
        is_agentic=True,
    )
    assert status_code == 200
    session_id = f"onboarding_analysis:{uuid4()}"
    try:
        response = client.base_client.post(
            _analysis_path(task.id),
            json={"session_id": session_id},
            headers=client.authorized_user_api_key_headers,
        )

        assert response.status_code == 200
        assert "text/event-stream" in response.headers["content-type"]
        assert response.headers["cache-control"] == "no-cache"
        assert response.headers["x-accel-buffering"] == "no"
        events = [
            (
                chunk.split("\n")[0].removeprefix("event: "),
                json.loads(chunk.split("\n")[1].removeprefix("data: ")),
            )
            for chunk in response.text.strip().split("\n\n")
        ]
        assert [kind for kind, _ in events] == ["progress", "progress", "result"]
        assert events[0][1] == {"line": PLAN_LINE, "level": "info"}
        assert events[1][1]["line"] == "Found no traces from the last 365 days."
        result = events[2][1]
        assert result["outcome"] == "insufficient_traces"
        assert result["report"]["totals"]["traces"] == 0
    finally:
        _delete_trace(session_id)
        client.delete_task(task.id)


@pytest.mark.unit_tests
def test_an_analysis_accepts_a_request_with_fields_it_no_longer_reads(
    client: GenaiEngineTestClientBase,
) -> None:
    _, task = client.create_task(
        f"onboarding_task_{random.random()}",
        is_agentic=True,
    )
    session_id = f"onboarding_analysis:{uuid4()}"
    try:
        response = client.base_client.post(
            _analysis_path(task.id),
            json={
                "session_id": session_id,
                "min_traces": 10,
                "connector_id": "connector-1",
                "sample_size": 500,
                "conversation": True,
                "explore": False,
            },
            headers=client.authorized_user_api_key_headers,
        )

        assert response.status_code == 200
        assert "event: result" in response.text
    finally:
        _delete_trace(session_id)
        client.delete_task(task.id)


@pytest.mark.unit_tests
def test_an_analysis_needs_a_caller_who_signed_in(
    client: GenaiEngineTestClientBase,
) -> None:
    response = client.base_client.post(_analysis_path(str(uuid4())), json={})

    assert response.status_code == 401


@pytest.mark.unit_tests
def test_an_analysis_of_a_task_that_does_not_exist_is_not_found(
    client: GenaiEngineTestClientBase,
) -> None:
    response = client.base_client.post(
        _analysis_path(str(uuid4())),
        json={},
        headers=client.authorized_user_api_key_headers,
    )

    assert response.status_code == 404


@pytest.mark.unit_tests
def test_an_analysis_refuses_a_request_it_does_not_know(
    client: GenaiEngineTestClientBase,
) -> None:
    _, task = client.create_task(
        f"onboarding_task_{random.random()}",
        is_agentic=True,
    )
    try:
        response = client.base_client.post(
            _analysis_path(task.id),
            json={"session_id": "x" * 129},
            headers=client.authorized_user_api_key_headers,
        )

        assert response.status_code == 400
    finally:
        client.delete_task(task.id)
