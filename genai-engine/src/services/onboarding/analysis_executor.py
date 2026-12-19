"""Runs a stored onboarding analysis in the background, as the experiment executors run
an experiment: on a daemon thread with a database session of its own, recording on the
analysis's row that it is running, every progress line in order, and how it ended.
"""

import logging
import threading
import traceback
from typing import Any, Optional

from sqlalchemy.orm import Session

from dependencies import db_session_context
from repositories.onboarding_analysis_repository import OnboardingAnalysisRepository
from schemas.internal_schemas import Task
from schemas.onboarding_schemas import OnboardingAnalysisRequest
from services.onboarding.analysis_service import (
    ANALYSIS_NAME,
    STILL_WORKING,
    OnboardingAnalysisService,
)
from services.onboarding.precomputed import precomputed_result

logger = logging.getLogger(__name__)


class _ProgressHandler(logging.Handler):
    """Adds each line the analysis tells its job to the analysis's stored lines, at
    the level it was told; a record below info only marks the run still working.

    Lines can come from the analysis's worker threads, so each is written on a session
    of its own, not the run's."""

    def __init__(self, analysis_id: str) -> None:
        super().__init__(level=STILL_WORKING)
        self.analysis_id = analysis_id

    def emit(self, record: logging.LogRecord) -> None:
        # `handle` holds the handler's lock around this: one line is stored at a time.
        line = record.getMessage()
        level = "warning" if record.levelno >= logging.WARNING else "info"
        try:
            with db_session_context() as db_session:
                repo = OnboardingAnalysisRepository(db_session)
                if record.levelno < logging.INFO:
                    repo.touch(self.analysis_id)
                else:
                    repo.add_progress(self.analysis_id, line, level)
        except Exception:
            # A line that could not be stored does not stop the analysis.
            logger.exception(
                f"Failed to store progress of onboarding analysis {self.analysis_id}",
            )


def progress_logger(analysis_id: str) -> logging.Logger:
    """A logger of its own for one run, whose lines are stored on the analysis."""
    job_logger = logging.Logger(ANALYSIS_NAME, level=STILL_WORKING)
    job_logger.propagate = False
    job_logger.addHandler(_ProgressHandler(analysis_id))
    return job_logger


class OnboardingAnalysisExecutor:
    """Handles asynchronous execution of the onboarding analysis of `task`, or of
    `traces` sent with the request when the agent's traces are in another tool and
    there is no task"""

    def __init__(
        self,
        task: Optional[Task],
        traces: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        self.task = task
        self.traces = traces

    def execute_analysis_async(
        self,
        analysis_id: str,
        request: OnboardingAnalysisRequest,
    ) -> None:
        """
        Start asynchronous execution of an analysis in a background thread.

        This method returns immediately after spawning the background thread.

        Args:
            analysis_id: ID of the stored analysis to run
            request: What the analysis was asked
        """
        thread = threading.Thread(
            target=self._execute_analysis,
            args=(analysis_id, request),
            name=ANALYSIS_NAME,
            daemon=True,
        )
        thread.start()
        logger.info(
            f"Started background execution for onboarding analysis {analysis_id}"
        )

    def _execute_analysis(
        self,
        analysis_id: str,
        request: OnboardingAnalysisRequest,
    ) -> None:
        """Execute an analysis in the background with its own database session."""
        with db_session_context() as db_session:
            self._execute_analysis_with_session(db_session, analysis_id, request)

    def _execute_analysis_with_session(
        self,
        db_session: Session,
        analysis_id: str,
        request: OnboardingAnalysisRequest,
    ) -> None:
        """Execute an analysis using the provided database session, which the analysis
        reads the task's traces and writes its own trace on until it ends."""
        repo = OnboardingAnalysisRepository(db_session)
        try:
            repo.mark_running(analysis_id)
            if self.traces is not None:
                saved = precomputed_result(self.traces, request.policies)
                if saved is not None:
                    progress_logger(analysis_id).info(
                        "Using the insights saved for this agent, without an analysis.",
                    )
                    repo.mark_completed(analysis_id, saved)
                    return
            analysis = OnboardingAnalysisService(
                db_session,
                self.task,
                self.traces,
            ).analysis(
                request,
                progress_logger(analysis_id),
            )
            # Ends the transaction the mark's refresh and the analysis's set-up reads
            # began, so the run holds no connection when its first progress line takes
            # one from the same pool. The run keeps nothing those reads loaded.
            db_session.rollback()
            repo.mark_completed(analysis_id, analysis.run(request))
        except Exception as e:
            # The type and where it was raised, not the message: a message can quote
            # the traces read.
            logger.error(
                f"Onboarding analysis {analysis_id} failed ({type(e).__name__}):\n"
                + "".join(traceback.format_tb(e.__traceback__)),
            )
            try:
                # A failed flush or commit leaves the session unusable until it is
                # rolled back; without this the FAILED mark below fails too.
                db_session.rollback()
                # The type only: a message can quote the traces read.
                repo.mark_failed(analysis_id, type(e).__name__)
            except Exception:
                logger.exception(
                    f"Failed to mark onboarding analysis {analysis_id} as failed",
                )
