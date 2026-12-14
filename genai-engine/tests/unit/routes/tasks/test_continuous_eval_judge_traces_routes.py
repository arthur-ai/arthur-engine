import uuid
from datetime import datetime, timezone
from typing import Generator
from unittest.mock import MagicMock, patch

import httpx
import pytest
from arthur_common.models.enums import ContinuousEvalRunStatus
from arthur_common.models.response_schemas import SpanWithMetricsResponse
from litellm.types.utils import ModelResponse
from pydantic import BaseModel

from db_models import (
    DatabaseAgenticAnnotation,
    DatabaseApiKey,
    DatabaseContinuousEvalTraceVerdict,
    DatabaseSpan,
    DatabaseTask,
    DatabaseTaskToMetrics,
    DatabaseTaskToRules,
    DatabaseTraceMetadata,
    DatabaseTraceTransform,
    DatabaseTraceTransformVersion,
)
from db_models.llm_eval_models import (
    DatabaseContinuousEval,
    DatabaseLLMEval,
    DatabaseLLMEvalVersionTag,
)
from schemas.request_schemas import JudgeTracesRequest, TraceToJudge
from schemas.response_schemas import JudgeTracesResponse
from services.continuous_eval.trace_judge_service import TraceJudgeService
from tests.clients.base_test_client import (
    GenaiEngineTestClientBase,
    override_get_db_session,
)
from utils import constants

AGENT_SPAN_NAME = "invoke_agent returns_desk"


class CreatedRecords(BaseModel):
    task_ids: list[str] = []
    api_key_ids: list[str] = []
    model_provider: bool = False


class JudgeTask(BaseModel):
    task_id: str
    enabled_eval_id: str


def _judge_response(score: int) -> MagicMock:
    response = MagicMock(spec=ModelResponse)
    response.choices = [MagicMock()]
    response.choices[0].message = {
        "content": f'{{"reason": "Judged {score}.", "score": {score}}}',
    }
    return response


def _trace(question: str) -> TraceToJudge:
    """A trace as a provider connector returns it: flat spans, OpenInference raw data."""
    trace_id = uuid.uuid4().hex
    now = datetime.now(timezone.utc)
    return TraceToJudge(
        trace_id=trace_id,
        start_time=now,
        spans=[
            SpanWithMetricsResponse(
                id=str(uuid.uuid4()),
                trace_id=trace_id,
                span_id=uuid.uuid4().hex[:16],
                span_name=AGENT_SPAN_NAME,
                start_time=now,
                end_time=now,
                status_code="Unset",
                created_at=now,
                updated_at=now,
                raw_data={
                    "name": AGENT_SPAN_NAME,
                    "attributes": {"input": {"value": question}},
                },
            ),
        ],
    )


@pytest.fixture
def created(
    client: GenaiEngineTestClientBase,
) -> Generator[CreatedRecords, None, None]:
    """Records what a test creates and removes all of it, whether setup or the test
    failed or not."""
    records = CreatedRecords()
    yield records

    if records.model_provider:
        client.base_client.delete(
            "/api/v1/model_providers/openai",
            headers=client.authorized_user_api_key_headers,
        )
    db_session = override_get_db_session()
    try:
        for task_id in records.task_ids:
            transform_ids = [
                row.id
                for row in db_session.query(DatabaseTraceTransform.id).filter(
                    DatabaseTraceTransform.task_id == task_id,
                )
            ]
            db_session.query(DatabaseTraceTransformVersion).filter(
                DatabaseTraceTransformVersion.transform_id.in_(transform_ids),
            ).delete()
            for table in (
                DatabaseContinuousEvalTraceVerdict,
                DatabaseContinuousEval,
                DatabaseTraceTransform,
                DatabaseLLMEvalVersionTag,
                DatabaseLLMEval,
                DatabaseTaskToRules,
                DatabaseTaskToMetrics,
            ):
                db_session.query(table).filter(table.task_id == task_id).delete()
            db_session.query(DatabaseTask).filter(DatabaseTask.id == task_id).delete()
        db_session.query(DatabaseApiKey).filter(
            DatabaseApiKey.id.in_(records.api_key_ids),
        ).delete()
        db_session.commit()
    finally:
        db_session.close()


@pytest.fixture
def judge_task(
    client: GenaiEngineTestClientBase,
    created: CreatedRecords,
) -> JudgeTask:
    """A task with an enabled and a disabled continuous eval."""
    status_code, task = client.create_task(name="judge_traces", is_agentic=True)
    assert status_code == 200
    created.task_ids.append(task.id)
    response = client.base_client.put(
        "/api/v1/model_providers/openai",
        json={"api_key": "test-key"},
        headers=client.authorized_user_api_key_headers,
    )
    assert response.status_code == 201
    created.model_provider = True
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
    return JudgeTask(task_id=task.id, enabled_eval_id=eval_ids[0])


def _post(
    client: GenaiEngineTestClientBase,
    task_id: str,
    request: JudgeTracesRequest,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return client.base_client.post(
        f"/api/v1/tasks/{task_id}/continuous_evals/judge_traces",
        json=request.model_dump(mode="json"),
        headers=headers or client.authorized_user_api_key_headers,
    )


def _judge(
    client: GenaiEngineTestClientBase,
    task_id: str,
    traces: list[TraceToJudge],
) -> JudgeTracesResponse:
    response = _post(client, task_id, JudgeTracesRequest(traces=traces))
    assert response.status_code == 200
    return JudgeTracesResponse.model_validate(response.json())


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.completion_cost", return_value=0.002)
@patch("clients.llm.llm_client.litellm.completion")
def test_judges_with_enabled_evals_and_reuses_verdicts(
    mock_completion: MagicMock,
    mock_completion_cost: MagicMock,
    client: GenaiEngineTestClientBase,
    judge_task: JudgeTask,
):
    mock_completion.return_value = _judge_response(1)
    traces = [_trace("Where is my parcel?"), _trace("Can I return shoes?")]

    first = _judge(client, judge_task.task_id, traces)
    assert mock_completion.call_count == 2
    assert first.continuous_eval_count == 1
    assert (first.judged_count, first.reused_count, first.left_count) == (2, 0, 0)
    for trace, judged in zip(traces, first.traces):
        assert judged.trace_id == trace.trace_id
        (annotation,) = judged.annotations
        assert annotation.continuous_eval_id == judge_task.enabled_eval_id
        assert annotation.annotation_type == "continuous_eval"
        assert annotation.run_status == ContinuousEvalRunStatus.PASSED
        assert annotation.annotation_score == 1
        assert annotation.cost == 0.002

    second = _judge(client, judge_task.task_id, traces)
    assert mock_completion.call_count == 2
    assert (second.judged_count, second.reused_count) == (0, 2)
    assert second.traces == first.traces


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.completion_cost", return_value=0.002)
@patch("clients.llm.llm_client.litellm.completion")
def test_judge_call_limit_leaves_traces_for_the_next_request(
    mock_completion: MagicMock,
    mock_completion_cost: MagicMock,
    client: GenaiEngineTestClientBase,
    judge_task: JudgeTask,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv(constants.TRACE_JUDGE_CALL_LIMIT_ENV_VAR, "1")
    mock_completion.return_value = _judge_response(0)
    traces = [_trace("one"), _trace("two"), _trace("three")]

    first = _judge(client, judge_task.task_id, traces)
    assert (first.judged_count, first.reused_count, first.left_count) == (1, 0, 2)
    assert [len(trace.annotations) for trace in first.traces] == [1, 0, 0]
    assert first.traces[0].annotations[0].run_status == ContinuousEvalRunStatus.FAILED

    second = _judge(client, judge_task.task_id, traces)
    assert (second.judged_count, second.reused_count, second.left_count) == (1, 1, 1)
    assert mock_completion.call_count == 2


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.completion_cost", return_value=0.002)
@patch("clients.llm.llm_client.litellm.completion")
def test_failed_judge_call_does_not_fail_the_batch(
    mock_completion: MagicMock,
    mock_completion_cost: MagicMock,
    client: GenaiEngineTestClientBase,
    judge_task: JudgeTask,
):
    mock_completion.side_effect = [RuntimeError("provider down"), _judge_response(1)]
    traces = [_trace("one"), _trace("two")]

    first = _judge(client, judge_task.task_id, traces)
    assert (first.judged_count, first.failed_count) == (1, 1)
    statuses = [trace.annotations[0].run_status for trace in first.traces]
    assert sorted(statuses) == [
        ContinuousEvalRunStatus.ERROR,
        ContinuousEvalRunStatus.PASSED,
    ]

    # The failed one was not stored, so it is judged again
    mock_completion.side_effect = None
    mock_completion.return_value = _judge_response(1)
    retry = _judge(client, judge_task.task_id, traces)
    assert (retry.judged_count, retry.reused_count, retry.failed_count) == (1, 1, 0)


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.completion_cost", return_value=0.002)
@patch("clients.llm.llm_client.litellm.completion")
def test_error_before_the_judge_call_is_not_counted_as_a_call(
    mock_completion: MagicMock,
    mock_completion_cost: MagicMock,
    client: GenaiEngineTestClientBase,
    judge_task: JudgeTask,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv(constants.TRACE_JUDGE_CALL_LIMIT_ENV_VAR, "1")
    mock_completion.return_value = _judge_response(1)

    with patch.object(
        TraceJudgeService,
        "_enforce_quota_once",
        side_effect=[RuntimeError("quota exceeded"), None],
    ):
        result = _judge(client, judge_task.task_id, [_trace("one"), _trace("two")])

    assert (result.judged_count, result.failed_count, result.left_count) == (1, 0, 0)
    assert [trace.annotations[0].run_status for trace in result.traces] == [
        ContinuousEvalRunStatus.ERROR,
        ContinuousEvalRunStatus.PASSED,
    ]
    assert mock_completion.call_count == 1


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.completion_cost", return_value=0.002)
@patch("clients.llm.llm_client.litellm.completion")
def test_judged_traces_are_not_stored(
    mock_completion: MagicMock,
    mock_completion_cost: MagicMock,
    client: GenaiEngineTestClientBase,
    judge_task: JudgeTask,
):
    mock_completion.return_value = _judge_response(1)
    traces = [_trace("Where is my parcel?")]
    trace_ids = [trace.trace_id for trace in traces]

    assert _judge(client, judge_task.task_id, traces).judged_count == 1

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
    judge_task: JudgeTask,
    created: CreatedRecords,
):
    status_code, validation_key = client.create_api_key(
        description="validation only",
        roles=[constants.VALIDATION_USER],
    )
    assert status_code == 200
    created.api_key_ids.append(validation_key.id)

    response = _post(
        client,
        judge_task.task_id,
        JudgeTracesRequest(traces=[_trace("one")]),
        headers={"Authorization": f"Bearer {validation_key.key}"},
    )
    assert response.status_code == 403


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.litellm.completion")
def test_span_of_another_trace_is_rejected(
    mock_completion: MagicMock,
    client: GenaiEngineTestClientBase,
    judge_task: JudgeTask,
):
    body = JudgeTracesRequest(traces=[_trace("one")]).model_dump(mode="json")
    body["traces"][0]["spans"][0]["trace_id"] = uuid.uuid4().hex

    response = client.base_client.post(
        f"/api/v1/tasks/{judge_task.task_id}/continuous_evals/judge_traces",
        json=body,
        headers=client.authorized_user_api_key_headers,
    )

    assert response.status_code == 400
    mock_completion.assert_not_called()


@pytest.mark.unit_tests
@patch("clients.llm.llm_client.litellm.completion")
def test_duplicate_trace_ids_are_rejected(
    mock_completion: MagicMock,
    client: GenaiEngineTestClientBase,
    judge_task: JudgeTask,
):
    trace = _trace("one").model_dump(mode="json")

    response = client.base_client.post(
        f"/api/v1/tasks/{judge_task.task_id}/continuous_evals/judge_traces",
        json={"traces": [trace, trace]},
        headers=client.authorized_user_api_key_headers,
    )

    assert response.status_code == 400
    mock_completion.assert_not_called()
