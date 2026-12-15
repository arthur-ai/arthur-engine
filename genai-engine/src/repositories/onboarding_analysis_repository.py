import logging
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from db_models.onboarding_models import DatabaseOnboardingAnalysis
from schemas.onboarding_schemas import (
    OnboardingAnalysisResult,
    OnboardingAnalysisRun,
    OnboardingAnalysisStatus,
    OnboardingProgressLine,
)

logger = logging.getLogger(__name__)

# A queued or running analysis that has not changed for this long is read as failed:
# its background thread is gone, most likely with the process that ran it. A live run
# writes its row when it starts, at each progress line, at each round of its tool loop
# and each model call of a sub-agent, and when it ends, so its longest silence is one
# model call with its retries, or one round's tool calls, well within this.
STALE_AFTER = timedelta(minutes=30)
# The error type of an analysis read as failed that way: no exception was caught.
ANALYSIS_LOST = "AnalysisLost"
# The states an analysis can still leave; once completed or failed, it stays so.
UNFINISHED = (OnboardingAnalysisStatus.QUEUED, OnboardingAnalysisStatus.RUNNING)


class OnboardingAnalysisRepository:
    def __init__(self, db_session: Session):
        self.db_session = db_session

    def _get_db_analysis(
        self,
        analysis_id: str,
        task_id: str | None = None,
        sent: bool = False,
    ) -> DatabaseOnboardingAnalysis:
        """Get database analysis by ID, of the task when one is given, or of traces
        sent with the request (no task) when `sent`, or raise 404"""
        q = self.db_session.query(DatabaseOnboardingAnalysis).filter(
            DatabaseOnboardingAnalysis.id == analysis_id,
        )
        if task_id is not None:
            q = q.filter(DatabaseOnboardingAnalysis.task_id == task_id)
        if sent:
            q = q.filter(DatabaseOnboardingAnalysis.task_id.is_(None))
        db_analysis = q.first()
        if not db_analysis:
            raise HTTPException(
                status_code=404,
                detail=f"Onboarding analysis {analysis_id} not found.",
            )
        return db_analysis

    @staticmethod
    def _db_analysis_to_schema(
        db_analysis: DatabaseOnboardingAnalysis,
    ) -> OnboardingAnalysisRun:
        return OnboardingAnalysisRun(
            id=db_analysis.id,
            task_id=db_analysis.task_id,
            status=OnboardingAnalysisStatus(db_analysis.status),
            progress=[
                OnboardingProgressLine.model_validate(said)
                for said in db_analysis.progress or []
            ],
            result=(
                OnboardingAnalysisResult.model_validate(db_analysis.result)
                if db_analysis.result is not None
                else None
            ),
            error_type=db_analysis.error_type,
            created_at=db_analysis.created_at,
            updated_at=db_analysis.updated_at,
            finished_at=db_analysis.finished_at,
        )

    def create_analysis(
        self,
        task_id: str | None,
        analysis_id: str,
    ) -> OnboardingAnalysisRun:
        """Create a new analysis, queued; of traces sent with the request when
        `task_id` is None"""
        now = datetime.now()
        db_analysis = DatabaseOnboardingAnalysis(
            id=analysis_id,
            task_id=task_id,
            status=OnboardingAnalysisStatus.QUEUED,
            progress=[],
            created_at=now,
            updated_at=now,
        )
        self.db_session.add(db_analysis)
        self.db_session.commit()
        self.db_session.refresh(db_analysis)
        return self._db_analysis_to_schema(db_analysis)

    def get_analysis(
        self,
        task_id: str | None,
        analysis_id: str,
    ) -> OnboardingAnalysisRun:
        """Get the task's analysis by ID, or, when `task_id` is None, the analysis of
        traces sent with the request. One left queued or running past `STALE_AFTER`
        is marked failed first."""
        db_analysis = self._get_db_analysis(
            analysis_id,
            task_id=task_id,
            sent=task_id is None,
        )
        stale_before = datetime.now() - STALE_AFTER
        if db_analysis.status in UNFINISHED and db_analysis.updated_at < stale_before:
            logger.warning(
                f"Marking onboarding analysis {analysis_id} as failed: unchanged "
                f"since {db_analysis.updated_at}.",
            )
            self._finish(
                db_analysis,
                OnboardingAnalysisStatus.FAILED,
                ANALYSIS_LOST,
                unchanged_before=stale_before,
            )
        return self._db_analysis_to_schema(db_analysis)

    def mark_running(self, analysis_id: str) -> None:
        """Mark the analysis running, unless it has already finished."""
        db_analysis = self._get_db_analysis(analysis_id)
        self._update_unfinished(
            db_analysis,
            status=OnboardingAnalysisStatus.RUNNING.value,
            updated_at=datetime.now(),
        )

    def add_progress(self, analysis_id: str, line: str, level: str) -> None:
        """Add `line` after the progress lines the analysis has already said."""
        db_analysis = self._get_db_analysis(analysis_id)
        # A new list, not an append: a JSON column is saved only when reassigned.
        db_analysis.progress = [
            *(db_analysis.progress or []),
            {"line": line, "level": level},
        ]
        db_analysis.updated_at = datetime.now()
        self.db_session.commit()

    def touch(self, analysis_id: str) -> None:
        """Record that the analysis is still working, with no progress line, unless it
        has already finished."""
        db_analysis = self._get_db_analysis(analysis_id)
        self._update_unfinished(db_analysis, updated_at=datetime.now())

    def mark_completed(
        self,
        analysis_id: str,
        result: OnboardingAnalysisResult,
    ) -> None:
        """Store the result and mark the analysis completed, unless it has already
        finished."""
        db_analysis = self._get_db_analysis(analysis_id)
        self._finish(
            db_analysis,
            OnboardingAnalysisStatus.COMPLETED,
            result=result.model_dump(mode="json"),
        )

    def mark_failed(self, analysis_id: str, error_type: str) -> None:
        """Mark the analysis failed, naming only the type of the error that ended
        it, unless it has already finished."""
        db_analysis = self._get_db_analysis(analysis_id)
        self._finish(db_analysis, OnboardingAnalysisStatus.FAILED, error_type)

    def _finish(
        self,
        db_analysis: DatabaseOnboardingAnalysis,
        status: OnboardingAnalysisStatus,
        error_type: str | None = None,
        result: dict[str, Any] | None = None,
        unchanged_before: datetime | None = None,
    ) -> None:
        now = datetime.now()
        if self._update_unfinished(
            db_analysis,
            unchanged_before,
            status=status.value,
            error_type=error_type,
            result=result,
            updated_at=now,
            finished_at=now,
        ):
            logger.info(
                f"Marked onboarding analysis {db_analysis.id} as {status.value}."
            )
        else:
            logger.warning(
                f"Onboarding analysis {db_analysis.id} had already finished as "
                f"{db_analysis.status}, or changed since it was read; not marked "
                f"{status.value}.",
            )

    def _update_unfinished(
        self,
        db_analysis: DatabaseOnboardingAnalysis,
        unchanged_before: datetime | None = None,
        **values: Any,
    ) -> bool:
        """Write `values` to the analysis in one update that applies only while it is
        queued or running, and, given `unchanged_before`, has not changed since then;
        False when nothing changed."""
        columns: dict[Any, Any] = dict(values)
        q = self.db_session.query(DatabaseOnboardingAnalysis).filter(
            DatabaseOnboardingAnalysis.id == db_analysis.id,
            DatabaseOnboardingAnalysis.status.in_([s.value for s in UNFINISHED]),
        )
        if unchanged_before is not None:
            q = q.filter(DatabaseOnboardingAnalysis.updated_at < unchanged_before)
        changed = q.update(columns, synchronize_session=False)
        self.db_session.commit()
        self.db_session.refresh(db_analysis)
        return changed > 0
