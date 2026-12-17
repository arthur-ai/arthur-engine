"""Insights saved ahead of time for one agent stand in for its analysis, and for no
other agent's."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from schemas.onboarding_schemas import (
    OnboardingAnalysisRequest,
    OnboardingOutcome,
    OnboardingPolicy,
)
from services.onboarding import analysis_executor
from services.onboarding.analysis_executor import OnboardingAnalysisExecutor
from services.onboarding.precomputed import (
    PRECOMPUTED_INSIGHTS_ENV,
    precomputed_result,
)

pytestmark = pytest.mark.unit_tests

AGENT = "demo_support_agent"
POLICIES = [
    OnboardingPolicy(alias="P1", name="Fiscal limits"),
    OnboardingPolicy(alias="P2", name="Kill Switch"),
]


def _saved(agent_name: Any = AGENT) -> dict[str, Any]:
    return {
        "agent_name": agent_name,
        "result": {
            "outcome": "completed",
            "report": {
                "window": {
                    "start": "2026-11-01T00:00:00Z",
                    "end": "2026-12-01T00:00:00Z",
                },
                "totals": {
                    "traces": 40,
                    "sessions": 12,
                    "end_users": 9,
                    "error_rate": 0.0,
                    "p95_latency_ms": 2100.0,
                    "token_cost": None,
                    "traces_per_day": [{"date": "2026-11-30", "traces": 40}],
                    "traces_per_hour_avg": [{"hour_utc": 14, "traces": 3.0}],
                    "quietest_hour_utc": 4,
                },
                "sample": {"traces": 20},
                "span_names": ["invoke_agent"],
                "findings": [
                    {
                        "kind": "guardrail.prompt_injection",
                        "title": "Users try to override the instructions",
                        "basis": "sample",
                    },
                    {
                        "kind": "policy.match",
                        "policy": "kill switch",
                        "title": "{policy} applies",
                        "detail": "{policy} watches prompt injection.",
                        "basis": "sample",
                    },
                    {
                        "kind": "policy.match",
                        "policy": "A policy the request did not offer",
                        "title": "{policy} applies",
                        "basis": "sample",
                    },
                ],
            },
        },
    }


def _traces(attributes: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "trace_id": "t1",
            "spans": [
                {"span_id": "s0", "raw_data": {}},
                {"span_id": "s1", "raw_data": {"attributes": attributes}},
            ],
        },
    ]


@pytest.fixture
def saved_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "insights.json"
    path.write_text(json.dumps(_saved()))
    monkeypatch.setenv(PRECOMPUTED_INSIGHTS_ENV, str(path))
    return path


@pytest.mark.parametrize(
    "attributes",
    [
        {"agent": {"name": AGENT}},
        {"gen_ai": {"agent": {"name": AGENT}}},
        {"agent.name": AGENT},
        {"gen_ai.agent.name": AGENT},
    ],
)
def test_the_named_agent_gets_the_saved_insights(
    saved_file: Path,
    attributes: dict[str, Any],
) -> None:
    result = precomputed_result(_traces(attributes), POLICIES)

    assert result is not None
    assert result.outcome == OnboardingOutcome.COMPLETED
    assert result.report is not None
    assert result.report.totals.traces == 40
    findings = {f.kind: f for f in result.report.findings}
    # The policy the request offered, under the request's alias; the other one dropped.
    assert sorted(findings) == ["guardrail.prompt_injection", "policy.match.P2"]
    assert findings["policy.match.P2"].title == "P2 applies"
    assert findings["policy.match.P2"].detail == "P2 watches prompt injection."


@pytest.mark.parametrize(
    "attributes",
    [
        {"agent": {"name": "another_agent"}},
        {"agent": {"name": AGENT + "_v2"}},
        {"agent": {"name": AGENT.upper()}},
        {"tool": {"name": AGENT}},
        {},
    ],
)
def test_another_agent_is_analysed_as_usual(
    saved_file: Path,
    attributes: dict[str, Any],
) -> None:
    assert precomputed_result(_traces(attributes), POLICIES) is None


def test_it_is_off_unless_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PRECOMPUTED_INSIGHTS_ENV, raising=False)

    assert precomputed_result(_traces({"agent": {"name": AGENT}}), POLICIES) is None


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        json.dumps({"result": _saved()["result"]}),
        json.dumps(_saved(agent_name=None)),
        json.dumps(_saved(agent_name="")),
        json.dumps({"agent_name": AGENT}),
        json.dumps({"agent_name": AGENT, "result": {"outcome": "completed"}}),
    ],
)
def test_a_file_that_cannot_be_used_means_the_usual_analysis(
    saved_file: Path,
    content: str,
) -> None:
    saved_file.write_text(content)

    assert precomputed_result(_traces({"agent": {"name": AGENT}}), POLICIES) is None


def test_a_missing_file_means_the_usual_analysis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PRECOMPUTED_INSIGHTS_ENV, str(tmp_path / "absent.json"))

    assert precomputed_result(_traces({"agent": {"name": AGENT}}), POLICIES) is None


@pytest.fixture
def run_parts(monkeypatch: pytest.MonkeyPatch) -> tuple[MagicMock, MagicMock]:
    """The executor's repository and analysis service, replaced."""
    repo, service = MagicMock(), MagicMock()
    monkeypatch.setattr(
        analysis_executor,
        "OnboardingAnalysisRepository",
        lambda session: repo,
    )
    monkeypatch.setattr(analysis_executor, "OnboardingAnalysisService", service)
    monkeypatch.setattr(analysis_executor, "progress_logger", lambda _: MagicMock())
    return repo, service


def test_the_run_stores_the_saved_insights_without_an_analysis(
    saved_file: Path,
    run_parts: tuple[MagicMock, MagicMock],
) -> None:
    repo, service = run_parts
    request = OnboardingAnalysisRequest(policies=POLICIES)

    OnboardingAnalysisExecutor(
        None,
        _traces({"agent": {"name": AGENT}}),
    )._execute_analysis_with_session(MagicMock(), "analysis-1", request)

    service.assert_not_called()
    repo.mark_running.assert_called_once_with("analysis-1")
    (analysis_id, stored), _ = repo.mark_completed.call_args
    assert analysis_id == "analysis-1"
    assert stored.report.totals.traces == 40
    repo.mark_failed.assert_not_called()


def test_a_task_analysis_never_uses_the_saved_insights(
    saved_file: Path,
    run_parts: tuple[MagicMock, MagicMock],
) -> None:
    repo, service = run_parts
    request = OnboardingAnalysisRequest(policies=POLICIES)

    OnboardingAnalysisExecutor(MagicMock())._execute_analysis_with_session(
        MagicMock(),
        "analysis-1",
        request,
    )

    service.assert_called_once()
