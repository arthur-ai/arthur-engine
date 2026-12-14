import uuid
from datetime import datetime, timezone
from typing import Any, Generator
from unittest.mock import MagicMock, patch

import pytest
from arthur_common.models.enums import ContinuousEvalRunStatus
from litellm.types.utils import ModelResponse

from db_models import (
    DatabaseAgenticAnnotation,
    DatabaseContinuousEvalTraceVerdict,
    DatabaseSpan,
    DatabaseTraceMetadata,
)
from tests.clients.base_test_client import (
    GenaiEngineTestClientBase,
    override_get_db_session,
)
from utils import constants

AGENT_SPAN_NAME = "invoke_agent returns_desk"


def _judge_response(score: int) -> MagicMock:
    response = MagicMock(spec=ModelResponse)
    response.choices = [MagicMock()]
    response.choices[0].message = {
        "content": f'{{"reason": "Judged {score}.", "score": {score}}}',
    }
    return response


def _trace(question: str) -> dict[str, Any]:
    """A trace as a provider connector returns it: flat spans, OpenInference raw data."""
    trace_id = uuid.uuid4().hex
    now = datetime.now(timezone.utc).isoformat()
    span_id = uuid.uuid4().hex[:16]
    return {
        "trace_id": trace_id,
        "start_time": now,
        "spans": [
            {
                "id": str(uuid.uuid4()),
                "trace_id": trace_id,
                "span_id": span_id,
                "parent_span_id": None,
                "span_name": AGENT_SPAN_NAME,
                "start_time": now,
                "end_time": now,
                "status_code": "Unset",
                "created_at": now,
                "updated_at": now,
                "raw_data": {
                    "name": AGENT_SPAN_NAME,
                    "attributes": {"input": {"value": question}},
                },
            },
        ],
    }


@pytest.fixture
def judge_task(
    client: GenaiEngineTestClientBase,
) -> Generator[tuple[str, list[str]], None, None]:
    """A task with an enabled and a disabled continuous eval; yields the task id and
    the enabled eval's id."""
    status_code, task = client.create_task(name="judge_traces", is_agentic=True)
    assert status_code == 200
    response = client.base_client.put(
        "/api/v1/model_providers/openai",
        json={"api_key": "test-key"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201
    status_code, llm_eval = client.save_llm_eval(
        task_id=task.id,
        llm_eval_name="answer_quality",
        llm_eval_data={
            "model_name": "gpt-4o",
            "model_provider": "openai",
            "instructions": "Is this a good question? {{question}}",
        },
    )
    assert status_code == 200
    status_code, transform = client.create_transform(
        task_id=task.id,
        name="question",
        description="The agent's input",
        definition={
            "variables": [
                {
                    "variable_name": "question",
                    "span_name": AGENT_SPAN_NAME,
                    "attribute_path": "attributes.input.value",
                },
            ],
        },
    )
    assert status_code == 200

    eval_ids = []
    for name in ("enabled_eval", "disabled_eval"):
        status_code, continuous_eval = client.save_continuous_eval(
            task_id=task.id,
            continuous_eval_data={
                "name": name,
                "llm_eval_name": llm_eval.name,
                "llm_eval_version": llm_eval.version,
                "transform_id": str(transform.id),
                "transform_variable_mapping": [
                    {"transform_variable": "question", "eval_variable": "question"},
                ],
            },
        )
        assert status_code == 200
        eval_ids.append(str(continuous_eval.id))
    status_code, _ = client.update_continuous_eval(eval_ids[1], {"enabled": False})
    assert status_code == 200

    yield task.id, eval_ids[:1]

    db_session = override_get_db_session()
    db_session.query(DatabaseContinuousEvalTraceVerdict).filter(
        DatabaseContinuousEvalTraceVerdict.task_id == task.id,
    ).delete()
    db_session.commit()
    client.base_client.delete(
        "/api/v1/model_providers/openai",
        headers=client.authorized_user_api_key_headers,
    )


def _judge(
    client: GenaiEngineTestClientBase,
    task_id: str,
    traces: list[dict[str, Any]],
    headers: dict | None = None,
) -> Any:
    return client.base_client.post(
        f"/api/v1/tasks/{task_id}/continuous_evals/judge_traces",
        json={"traces": traces},
        headers=headers or client.authorized_user_api_key_headers,
    )


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.completion_cost", return_value=0.002)
@patch("clients.llm.llm_client.litellm.completion")
def test_judges_with_enabled_evals_and_reuses_verdicts(
    mock_completion: MagicMock,
    mock_completion_cost: MagicMock,
    client: GenaiEngineTestClientBase,
    judge_task: tuple[str, list[str]],
):
    task_id, enabled_eval_ids = judge_task
    mock_completion.return_value = _judge_response(1)
    traces = [_trace("Where is my parcel?"), _trace("Can I return shoes?")]

    first = _judge(client, task_id, traces)
    assert first.status_code == 200
    body = first.json()
    assert mock_completion.call_count == 2
    assert body["continuous_eval_count"] == 1
    assert (body["judged_count"], body["reused_count"], body["left_count"]) == (
        2,
        0,
        0,
    )
    for trace, judged in zip(traces, body["traces"]):
        assert judged["trace_id"] == trace["trace_id"]
        (annotation,) = judged["annotations"]
        assert annotation["continuous_eval_id"] == enabled_eval_ids[0]
        assert annotation["annotation_type"] == "continuous_eval"
        assert annotation["run_status"] == ContinuousEvalRunStatus.PASSED.value
        assert annotation["annotation_score"] == 1
        assert annotation["cost"] == 0.002

    second = _judge(client, task_id, traces)
    assert second.status_code == 200
    assert mock_completion.call_count == 2
    assert (second.json()["judged_count"], second.json()["reused_count"]) == (0, 2)
    assert second.json()["traces"] == body["traces"]


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.completion_cost", return_value=0.002)
@patch("clients.llm.llm_client.litellm.completion")
def test_judge_call_limit_leaves_traces_for_the_next_request(
    mock_completion: MagicMock,
    mock_completion_cost: MagicMock,
    client: GenaiEngineTestClientBase,
    judge_task: tuple[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
):
    task_id, _ = judge_task
    monkeypatch.setenv(constants.TRACE_JUDGE_CALL_LIMIT_ENV_VAR, "1")
    mock_completion.return_value = _judge_response(0)
    traces = [_trace("one"), _trace("two"), _trace("three")]

    first = _judge(client, task_id, traces).json()
    assert (first["judged_count"], first["reused_count"], first["left_count"]) == (
        1,
        0,
        2,
    )
    assert [len(trace["annotations"]) for trace in first["traces"]] == [1, 0, 0]
    assert (
        first["traces"][0]["annotations"][0]["run_status"]
        == ContinuousEvalRunStatus.FAILED.value
    )

    second = _judge(client, task_id, traces).json()
    assert (second["judged_count"], second["reused_count"], second["left_count"]) == (
        1,
        1,
        1,
    )
    assert mock_completion.call_count == 2


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.completion_cost", return_value=0.002)
@patch("clients.llm.llm_client.litellm.completion")
def test_failed_judge_call_does_not_fail_the_batch(
    mock_completion: MagicMock,
    mock_completion_cost: MagicMock,
    client: GenaiEngineTestClientBase,
    judge_task: tuple[str, list[str]],
):
    task_id, _ = judge_task
    mock_completion.side_effect = [RuntimeError("provider down"), _judge_response(1)]
    traces = [_trace("one"), _trace("two")]

    response = _judge(client, task_id, traces)
    assert response.status_code == 200
    body = response.json()
    assert (body["judged_count"], body["failed_count"]) == (1, 1)
    statuses = [trace["annotations"][0]["run_status"] for trace in body["traces"]]
    assert sorted(statuses) == [
        ContinuousEvalRunStatus.ERROR.value,
        ContinuousEvalRunStatus.PASSED.value,
    ]

    # The failed one was not stored, so it is judged again
    mock_completion.side_effect = None
    mock_completion.return_value = _judge_response(1)
    retry = _judge(client, task_id, traces).json()
    assert (retry["judged_count"], retry["reused_count"], retry["failed_count"]) == (
        1,
        1,
        0,
    )


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.completion_cost", return_value=0.002)
@patch("clients.llm.llm_client.litellm.completion")
def test_judged_traces_are_not_stored(
    mock_completion: MagicMock,
    mock_completion_cost: MagicMock,
    client: GenaiEngineTestClientBase,
    judge_task: tuple[str, list[str]],
):
    task_id, _ = judge_task
    mock_completion.return_value = _judge_response(1)
    traces = [_trace("Where is my parcel?")]
    trace_ids = [trace["trace_id"] for trace in traces]

    assert _judge(client, task_id, traces).json()["judged_count"] == 1

    db_session = override_get_db_session()
    for table in (DatabaseSpan, DatabaseTraceMetadata, DatabaseAgenticAnnotation):
        assert (
            db_session.query(table).filter(table.trace_id.in_(trace_ids)).count() == 0
        )
    verdict = (
        db_session.query(DatabaseContinuousEvalTraceVerdict)
        .filter(DatabaseContinuousEvalTraceVerdict.trace_id.in_(trace_ids))
        .one()
    )
    assert verdict.annotation_score == 1


@pytest.mark.unit_tests
def test_judge_traces_needs_task_write(
    client: GenaiEngineTestClientBase,
    judge_task: tuple[str, list[str]],
):
    task_id, _ = judge_task
    status_code, validation_key = client.create_api_key(
        description="validation only",
        roles=[constants.VALIDATION_USER],
    )
    assert status_code == 200

    response = _judge(
        client,
        task_id,
        [_trace("one")],
        headers={"Authorization": f"Bearer {validation_key.key}"},
    )
    assert response.status_code == 403
