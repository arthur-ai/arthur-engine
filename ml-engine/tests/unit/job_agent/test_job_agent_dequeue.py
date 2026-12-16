"""What the job agent says about itself when it asks the Platform for work.

The Platform hands TEST_DISCOVERY_SOURCE jobs only to an engine whose last dequeue
declared `discovery_source_test=true`, task syncs only to one that declared
`agent_task_sync=true`, ONBOARDING_ANALYSIS jobs only to one that declared
`onboarding_analysis=true`, and fetches below the trace level only to one that declared
`trace_view_levels=true`. Each declaration must be made exactly when the installed
arthur-client can both send it and run the job, and never otherwise.
"""

import json
from typing import Optional

import pytest
from arthur_client.api_bindings import JobDequeueParameters, User
from pytest_httpserver import HTTPServer

import job_agent
from arthur_client_support import (
    DEQUEUE_DECLARES_AGENT_TASK_SYNC,
    DEQUEUE_DECLARES_DISCOVERY_SOURCE_TEST,
    DEQUEUE_DECLARES_ONBOARDING_ANALYSIS,
    DEQUEUE_DECLARES_TRACE_VIEW_LEVELS,
    ONBOARDING_ANALYSIS_SUPPORTED,
    TEST_DISCOVERY_SOURCE_SUPPORTED,
)
from job_agent import JobAgent

DECLARES = DEQUEUE_DECLARES_DISCOVERY_SOURCE_TEST and TEST_DISCOVERY_SOURCE_SUPPORTED
DECLARES_ONBOARDING = (
    DEQUEUE_DECLARES_ONBOARDING_ANALYSIS and ONBOARDING_ANALYSIS_SUPPORTED
)


class _DequeueParametersWithOnboarding(JobDequeueParameters):
    onboarding_analysis: Optional[bool] = None


def _dequeue_body(
    app_plane_http_server: HTTPServer,
    test_data_plane_user: User,
) -> dict:
    dequeue_url = f"/api/v1/data_planes/{test_data_plane_user.data_plane_id}/jobs/next"
    app_plane_http_server.expect_request(dequeue_url).respond_with_data(
        "Internal Server Error",
        status=500,
    )

    JobAgent().handle()

    [request] = [req for req, _ in app_plane_http_server.log if req.path == dequeue_url]
    body: dict = json.loads(request.data)
    return body


def test_the_dequeue_declares_test_connection_only_when_the_client_can(
    app_plane_http_server: HTTPServer,
    test_data_plane_user: User,
) -> None:
    body = _dequeue_body(app_plane_http_server, test_data_plane_user)

    assert "memory_limit_mb" in body
    if DECLARES:
        assert body["discovery_source_test"] is True
    else:
        # Exactly the request an engine sent before the field existed.
        assert "discovery_source_test" not in body


def test_the_dequeue_declares_task_sync_only_when_the_client_can(
    app_plane_http_server: HTTPServer,
    test_data_plane_user: User,
) -> None:
    body = _dequeue_body(app_plane_http_server, test_data_plane_user)

    if DEQUEUE_DECLARES_AGENT_TASK_SYNC:
        assert body["agent_task_sync"] is True
    else:
        assert "agent_task_sync" not in body


def test_the_dequeue_declares_trace_view_levels_only_when_the_client_can(
    app_plane_http_server: HTTPServer,
    test_data_plane_user: User,
) -> None:
    body = _dequeue_body(app_plane_http_server, test_data_plane_user)

    if DEQUEUE_DECLARES_TRACE_VIEW_LEVELS:
        assert body["trace_view_levels"] is True
    else:
        assert "trace_view_levels" not in body


def test_the_dequeue_declares_onboarding_analysis_only_when_the_client_can(
    app_plane_http_server: HTTPServer,
    test_data_plane_user: User,
) -> None:
    body = _dequeue_body(app_plane_http_server, test_data_plane_user)

    if DECLARES_ONBOARDING:
        assert body["onboarding_analysis"] is True
    else:
        assert "onboarding_analysis" not in body


@pytest.mark.parametrize(
    ("can_run", "can_declare"),
    [(True, True), (True, False), (False, True)],
)
def test_the_dequeue_declares_onboarding_analysis_when_the_client_can(
    app_plane_http_server: HTTPServer,
    test_data_plane_user: User,
    monkeypatch: pytest.MonkeyPatch,
    can_run: bool,
    can_declare: bool,
) -> None:
    # No published client has the field yet: stand in one that has it, or has one
    # half of what the job needs.
    monkeypatch.setattr(job_agent, "ONBOARDING_ANALYSIS_SUPPORTED", can_run)
    monkeypatch.setattr(job_agent, "DEQUEUE_DECLARES_ONBOARDING_ANALYSIS", can_declare)
    monkeypatch.setattr(
        job_agent, "JobDequeueParameters", _DequeueParametersWithOnboarding
    )

    body = _dequeue_body(app_plane_http_server, test_data_plane_user)

    if can_run and can_declare:
        assert body["onboarding_analysis"] is True
    else:
        assert "onboarding_analysis" not in body


def test_a_client_without_any_field_sends_the_old_request(
    app_plane_http_server: HTTPServer,
    test_data_plane_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Whatever client is installed, stand in one with none of the fields.
    for capability in (
        "TEST_DISCOVERY_SOURCE_SUPPORTED",
        "DEQUEUE_DECLARES_DISCOVERY_SOURCE_TEST",
        "DEQUEUE_DECLARES_AGENT_TASK_SYNC",
        "ONBOARDING_ANALYSIS_SUPPORTED",
        "DEQUEUE_DECLARES_ONBOARDING_ANALYSIS",
        "DEQUEUE_DECLARES_TRACE_VIEW_LEVELS",
    ):
        monkeypatch.setattr(job_agent, capability, False)

    body = _dequeue_body(app_plane_http_server, test_data_plane_user)

    # Exactly the request an engine sent before any of the fields existed.
    assert set(body) == {"memory_limit_mb"}
