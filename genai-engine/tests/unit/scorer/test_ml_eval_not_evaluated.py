import uuid
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from arthur_common.models.enums import (
    AgenticAnnotationType,
    ContinuousEvalRunStatus,
    RuleResultEnum,
)
from sqlalchemy import delete

from db_models import DatabaseAgenticAnnotation, DatabaseTask, DatabaseTraceMetadata
from repositories.span_repository import SpanRepository
from schemas.response_schemas import EvalRunResponse
from schemas.scorer_schemas import RuleScore, ScorerRuleDetails
from scorer.base_ml_scorer import SkippedEvalRunResponse
from scorer.ml_scorers import (
    PromptInjectionMLScorer,
    ToxicityMLScorer,
    run_ml_scorer,
)
from services.continuous_eval.continuous_eval_queue_service import annotation_result
from tests.clients.base_test_client import override_get_db_session
from utils import model_load
from utils.constants import DEFAULT_ORG_ID

PII_TEXT = "My SSN is 536-22-8814"


def _rule_score(result: RuleResultEnum, message: str | None = None) -> RuleScore:
    return RuleScore(
        result=result,
        details=ScorerRuleDetails(message=message) if message else None,
        prompt_tokens=0,
        completion_tokens=0,
    )


@pytest.mark.unit_tests
@pytest.mark.parametrize("eval_kind", ["pii", "pii_v1"])
def test_pii_ml_eval_without_models_is_not_evaluated(monkeypatch, eval_kind):
    # With GENAI_ENGINE_SKIP_MODEL_LOADING no PII model is loaded, so the classifier
    # would pass any text. The ML eval reports that it could not evaluate instead.
    monkeypatch.setattr(model_load, "skip_model_loading", lambda: True)
    monkeypatch.setattr(model_load, "PII_PRESIDIO_ANALYZER", None)
    monkeypatch.setattr(model_load, "PII_DATE_NLP", None)

    result = run_ml_scorer(eval_kind, PII_TEXT, {})

    assert isinstance(result, SkippedEvalRunResponse)
    assert result.reason == "Not evaluated: the PII models are not loaded."


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "ml_scorer,config,model_name",
    [
        (ToxicityMLScorer, {}, "toxicity"),
        (PromptInjectionMLScorer, {}, "prompt injection"),
    ],
)
def test_check_without_its_model_is_not_evaluated(ml_scorer, config, model_name):
    scorer = MagicMock()
    scorer.score.return_value = _rule_score(RuleResultEnum.MODEL_NOT_AVAILABLE)

    result = ml_scorer(scorer).run("What is the capital of France?", config)

    assert isinstance(result, SkippedEvalRunResponse)
    assert result.reason == f"Not evaluated: the {model_name} model is not loaded."


@pytest.mark.unit_tests
def test_skipped_check_is_not_evaluated_and_keeps_its_reason():
    scorer = MagicMock()
    scorer.score.return_value = _rule_score(
        RuleResultEnum.SKIPPED,
        "Toxicity threshold must be a float. Skipping toxicity check.",
    )

    result = ToxicityMLScorer(scorer).run("hello there", {})

    assert isinstance(result, SkippedEvalRunResponse)
    assert result.reason == (
        "Not evaluated: Toxicity threshold must be a float. Skipping toxicity check."
    )


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "result,score",
    [(RuleResultEnum.PASS, 1), (RuleResultEnum.FAIL, 0)],
)
def test_evaluated_results_are_unchanged(result, score):
    scorer = MagicMock()
    scorer.score.return_value = _rule_score(result)

    response = PromptInjectionMLScorer(scorer).run("hello", {})

    assert not isinstance(response, SkippedEvalRunResponse)
    assert response.score == score


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "eval_run_result,run_status,annotation_score",
    [
        (
            SkippedEvalRunResponse(reason="Not evaluated", score=0, cost=""),
            ContinuousEvalRunStatus.SKIPPED.value,
            None,
        ),
        (
            EvalRunResponse(reason="No issues detected.", score=1, cost=""),
            ContinuousEvalRunStatus.PASSED.value,
            1,
        ),
        (
            EvalRunResponse(reason="Issues detected.", score=0, cost=""),
            ContinuousEvalRunStatus.FAILED.value,
            0,
        ),
    ],
)
def test_continuous_eval_records_a_not_evaluated_result_as_skipped(
    eval_run_result,
    run_status,
    annotation_score,
):
    assert annotation_result(eval_run_result) == (run_status, annotation_score)


@pytest.mark.unit_tests
def test_skipped_runs_do_not_count_toward_the_success_rate():
    db_session = override_get_db_session()
    now = datetime.now()
    task_id = str(uuid.uuid4())
    trace_id = str(uuid.uuid4())
    db_session.add(
        DatabaseTask(
            id=task_id,
            name=f"skipped_runs_{task_id[:8]}",
            created_at=now,
            updated_at=now,
            is_agentic=True,
            archived=False,
            org_id=DEFAULT_ORG_ID,
        ),
    )
    db_session.add(
        DatabaseTraceMetadata(
            trace_id=trace_id,
            task_id=task_id,
            org_id=DEFAULT_ORG_ID,
            start_time=now,
            end_time=now,
            span_count=0,
        ),
    )
    continuous_eval_id = uuid.uuid4()
    annotation_ids = []
    for status, score in [
        (ContinuousEvalRunStatus.PASSED.value, 1),
        (ContinuousEvalRunStatus.FAILED.value, 0),
        (ContinuousEvalRunStatus.SKIPPED.value, None),
        (ContinuousEvalRunStatus.SKIPPED.value, None),
    ]:
        annotation_id = uuid.uuid4()
        annotation_ids.append(annotation_id)
        db_session.add(
            DatabaseAgenticAnnotation(
                id=annotation_id,
                annotation_type=AgenticAnnotationType.CONTINUOUS_EVAL.value,
                trace_id=trace_id,
                continuous_eval_id=continuous_eval_id,
                annotation_score=score,
                run_status=status,
                created_at=now,
                updated_at=now,
                org_id=DEFAULT_ORG_ID,
            ),
        )
    db_session.commit()

    try:
        overview = SpanRepository(
            db_session,
            MagicMock(),
            MagicMock(),
        ).get_trace_overview_for_tasks(
            [task_id],
            now - timedelta(minutes=1),
            now + timedelta(minutes=1),
        )

        # One passed and one failed run; the two skipped runs are left out
        assert overview.overviews[0].eval_count == 2
        assert overview.overviews[0].continuous_eval_success_rate == 0.5
    finally:
        db_session.execute(
            delete(DatabaseAgenticAnnotation).where(
                DatabaseAgenticAnnotation.id.in_(annotation_ids),
            ),
        )
        db_session.execute(
            delete(DatabaseTraceMetadata).where(
                DatabaseTraceMetadata.trace_id == trace_id,
            ),
        )
        db_session.execute(delete(DatabaseTask).where(DatabaseTask.id == task_id))
        db_session.commit()
        db_session.close()
