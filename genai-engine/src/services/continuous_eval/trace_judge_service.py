import logging
import uuid
from datetime import datetime, timezone
from typing import Optional

from arthur_common.models.enums import (
    AgenticAnnotationType,
    ContinuousEvalRunStatus,
    EvalType,
    PaginationSortMethod,
)
from arthur_common.models.response_schemas import (
    AgenticAnnotationResponse,
    TraceResponse,
)
from fastapi import HTTPException
from sqlalchemy.orm import Session

from config.config import Config
from db_models import DatabaseContinuousEvalTraceVerdict
from db_models.llm_eval_models import DatabaseContinuousEval
from repositories.continuous_eval_trace_verdicts_repository import (
    ContinuousEvalTraceVerdictsRepository,
)
from repositories.continuous_evals_repository import is_trace_sampled
from repositories.organizations_repository import (
    enforce_token_quota,
    extract_token_limit_message,
)
from schemas.internal_schemas import Span, Task
from schemas.request_schemas import JudgeTracesRequest, TraceToJudge
from schemas.response_schemas import JudgedTraceResponse, JudgeTracesResponse
from services.continuous_eval.continuous_eval_queue_service import (
    ContinuousEvalOutcome,
    prepare_continuous_eval_run,
    run_prepared_continuous_eval,
)
from services.trace.tree_building_service import TreeBuildingService

logger = logging.getLogger(__name__)


def _annotation(
    db_continuous_eval: DatabaseContinuousEval,
    trace_id: str,
    outcome: ContinuousEvalOutcome,
    created_at: datetime,
) -> AgenticAnnotationResponse:
    # The same eval, eval version and trace always get the same id, so a result
    # returned again is the same annotation
    annotation_id = uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"{db_continuous_eval.id}/{db_continuous_eval.llm_eval_name}/"
        f"{db_continuous_eval.llm_eval_version}/{trace_id}",
    )
    return AgenticAnnotationResponse(
        id=str(annotation_id),
        annotation_type=AgenticAnnotationType.CONTINUOUS_EVAL,
        trace_id=trace_id,
        continuous_eval_id=str(db_continuous_eval.id),
        continuous_eval_name=db_continuous_eval.name,
        eval_type=EvalType(db_continuous_eval.eval_type),
        eval_name=db_continuous_eval.llm_eval_name,
        eval_version=db_continuous_eval.llm_eval_version,
        annotation_score=outcome.annotation_score,
        annotation_description=outcome.annotation_description,
        run_status=outcome.run_status,
        cost=outcome.cost,
        created_at=created_at,
        updated_at=created_at,
    )


def _verdict_outcome(
    verdict: DatabaseContinuousEvalTraceVerdict,
) -> ContinuousEvalOutcome:
    return ContinuousEvalOutcome(
        run_status=ContinuousEvalRunStatus(verdict.run_status),
        annotation_score=verdict.annotation_score,
        annotation_description=verdict.annotation_description,
        cost=verdict.cost,
    )


def _build_trace(task_id: str, trace: TraceToJudge) -> TraceResponse:
    """Nests the trace's spans the way a stored trace's are nested."""
    spans = [
        Span.model_validate(
            {
                **span.model_dump(
                    exclude={"metric_results", "input_content", "output_content"},
                ),
                "task_id": task_id,
            },
        )
        for span in trace.spans
    ]
    return TreeBuildingService().group_spans_into_traces(
        spans,
        PaginationSortMethod.ASCENDING,
    )[0]


class TraceJudgeService:
    """Runs a task's enabled continuous evals on traces sent in a request, for
    traces kept in another tool. The traces are not stored; each verdict is, so a
    trace sent again gets its verdict back without a new judge call."""

    def __init__(self, db_session: Session):
        self.db_session = db_session
        self.verdicts_repository = ContinuousEvalTraceVerdictsRepository(db_session)

    def judge_traces(
        self,
        task: Task,
        request: JudgeTracesRequest,
    ) -> JudgeTracesResponse:
        db_continuous_evals = (
            self.db_session.query(DatabaseContinuousEval)
            .filter(
                DatabaseContinuousEval.task_id == task.id,
                DatabaseContinuousEval.enabled == True,
            )
            .all()
        )
        call_limit = Config.trace_judge_call_limit()
        if request.max_judge_calls is not None:
            call_limit = min(call_limit, request.max_judge_calls)

        stored = {
            (
                verdict.continuous_eval_id,
                verdict.eval_name,
                verdict.eval_version,
                verdict.trace_id,
            ): verdict
            for verdict in (
                self.verdicts_repository.get_verdicts(
                    task.id,
                    [db_eval.id for db_eval in db_continuous_evals],
                    [trace.trace_id for trace in request.traces],
                )
                if db_continuous_evals
                else []
            )
        }

        judged = reused = left = failed = 0
        quota_error: Optional[str] = None
        quota_checked = False
        results = []
        for trace_to_judge in request.traces:
            annotations = []
            trace: Optional[TraceResponse] = None
            for db_eval in db_continuous_evals:
                trace_id = trace_to_judge.trace_id
                if not is_trace_sampled(trace_id, db_eval.sample_rate):
                    continue
                verdict = stored.get(
                    (
                        db_eval.id,
                        db_eval.llm_eval_name,
                        db_eval.llm_eval_version,
                        trace_id,
                    ),
                )
                if verdict is not None:
                    reused += 1
                    annotations.append(
                        _annotation(
                            db_eval,
                            trace_id,
                            _verdict_outcome(verdict),
                            verdict.created_at,
                        ),
                    )
                    continue

                try:
                    trace = trace or _build_trace(task.id, trace_to_judge)
                    prepared = prepare_continuous_eval_run(
                        self.db_session,
                        db_eval,
                        trace,
                    )
                    # A run that needs no judge call is cheap to repeat, so it is not
                    # stored: a trace read again with its late spans gets judged
                    if isinstance(prepared, ContinuousEvalOutcome):
                        annotations.append(
                            _annotation(db_eval, trace_id, prepared, datetime.now()),
                        )
                        continue
                    if judged + failed >= call_limit:
                        left += 1
                        continue
                    if not quota_checked:
                        quota_checked = True
                        try:
                            enforce_token_quota(task.org_id)
                        except HTTPException as exc:
                            quota_error = extract_token_limit_message(exc) or str(exc)
                    if quota_error is not None:
                        raise ValueError(quota_error)
                    # Cache breakpoints are left off: whether one pays off is
                    # counted from stored annotations, which these runs don't write
                    outcome = run_prepared_continuous_eval(
                        prepared,
                        org_id=task.org_id,
                        add_cache_breakpoint=False,
                    )
                except Exception as e:
                    logger.error(
                        f"Error judging trace {trace_id} with continuous eval "
                        f"{db_eval.id}: {e}",
                        exc_info=True,
                    )
                    failed += 1
                    annotations.append(
                        _annotation(
                            db_eval,
                            trace_id,
                            ContinuousEvalOutcome(
                                run_status=ContinuousEvalRunStatus.ERROR,
                                annotation_description=extract_token_limit_message(e)
                                or str(e),
                            ),
                            datetime.now(),
                        ),
                    )
                    continue

                judged += 1
                verdict = self.verdicts_repository.save_verdict(
                    DatabaseContinuousEvalTraceVerdict(
                        continuous_eval_id=db_eval.id,
                        eval_name=db_eval.llm_eval_name,
                        eval_version=db_eval.llm_eval_version,
                        trace_id=trace_id,
                        task_id=task.id,
                        org_id=task.org_id,
                        run_status=outcome.run_status.value,
                        annotation_score=outcome.annotation_score,
                        annotation_description=outcome.annotation_description,
                        cost=outcome.cost,
                        trace_start_time=trace_to_judge.start_time.astimezone(
                            timezone.utc,
                        ).replace(tzinfo=None),
                        created_at=datetime.now(),
                    ),
                )
                annotations.append(
                    _annotation(
                        db_eval,
                        trace_id,
                        _verdict_outcome(verdict),
                        verdict.created_at,
                    ),
                )
            results.append(
                JudgedTraceResponse(
                    trace_id=trace_to_judge.trace_id,
                    annotations=annotations,
                ),
            )

        return JudgeTracesResponse(
            traces=results,
            continuous_eval_count=len(db_continuous_evals),
            judged_count=judged,
            reused_count=reused,
            left_count=left,
            failed_count=failed,
        )
