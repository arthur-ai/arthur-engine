from datetime import datetime, timedelta
from typing import Generator
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session

from db_models.onboarding_models import DatabaseOnboardingAnalysis
from repositories.onboarding_analysis_repository import (
    ANALYSIS_LOST,
    STALE_AFTER,
    OnboardingAnalysisRepository,
)
from schemas.onboarding_schemas import (
    OnboardingAnalysisResult,
    OnboardingAnalysisStatus,
    OnboardingOutcome,
)
from services.onboarding.analysis_executor import progress_logger
from services.onboarding.analysis_service import Progress
from tests.clients.base_test_client import override_get_db_session

TASK_ID = "onboarding-analysis-repository-task"
RESULT = {
    "outcome": "insufficient_traces",
    "report": {
        "window": {
            "start": "2026-01-01T00:00:00Z",
            "end": "2026-01-31T00:00:00Z",
        },
        "totals": {
            "traces": 0,
            "sessions": 0,
            "end_users": 0,
            "error_rate": None,
            "p95_latency_ms": None,
            "token_cost": None,
            "traces_per_day": [],
            "traces_per_hour_avg": [],
            "quietest_hour_utc": None,
        },
    },
}


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    session = override_get_db_session()
    yield session
    session.query(DatabaseOnboardingAnalysis).filter(
        DatabaseOnboardingAnalysis.task_id == TASK_ID,
    ).delete(synchronize_session=False)
    session.commit()
    session.close()


def _created(repo: OnboardingAnalysisRepository) -> str:
    analysis_id = str(uuid4())
    repo.create_analysis(task_id=TASK_ID, analysis_id=analysis_id)
    return analysis_id


@pytest.mark.unit_tests
def test_create_analysis_stores_it_queued(db_session: Session) -> None:
    repo = OnboardingAnalysisRepository(db_session)
    analysis_id = str(uuid4())

    created = repo.create_analysis(task_id=TASK_ID, analysis_id=analysis_id)

    assert created.id == analysis_id
    assert created.task_id == TASK_ID
    assert created.status == OnboardingAnalysisStatus.QUEUED
    assert created.progress == []
    assert created.result is None
    assert created.finished_at is None
    assert repo.get_analysis(TASK_ID, analysis_id) == created


@pytest.mark.unit_tests
def test_progress_keeps_every_line_in_the_order_said(db_session: Session) -> None:
    repo = OnboardingAnalysisRepository(db_session)
    analysis_id = _created(repo)

    repo.mark_running(analysis_id)
    repo.add_progress(analysis_id, "Reading your agent's traces.", "info")
    repo.add_progress(analysis_id, "The analysis could not finish.", "warning")

    read = repo.get_analysis(TASK_ID, analysis_id)
    assert read.status == OnboardingAnalysisStatus.RUNNING
    assert [(said.line, said.level) for said in read.progress] == [
        ("Reading your agent's traces.", "info"),
        ("The analysis could not finish.", "warning"),
    ]
    assert read.finished_at is None


@pytest.mark.unit_tests
def test_a_completed_analysis_returns_its_result(db_session: Session) -> None:
    repo = OnboardingAnalysisRepository(db_session)
    analysis_id = _created(repo)
    result = OnboardingAnalysisResult.model_validate(RESULT)

    repo.mark_running(analysis_id)
    repo.mark_completed(analysis_id, result)

    read = repo.get_analysis(TASK_ID, analysis_id)
    assert read.status == OnboardingAnalysisStatus.COMPLETED
    assert read.result == result
    assert read.result is not None
    assert read.result.outcome == OnboardingOutcome.INSUFFICIENT_TRACES
    assert read.error_type is None
    assert read.finished_at is not None


@pytest.mark.unit_tests
def test_a_failed_analysis_keeps_only_its_error_type(db_session: Session) -> None:
    repo = OnboardingAnalysisRepository(db_session)
    analysis_id = _created(repo)

    repo.mark_failed(analysis_id, "RuntimeError")

    read = repo.get_analysis(TASK_ID, analysis_id)
    assert read.status == OnboardingAnalysisStatus.FAILED
    assert read.error_type == "RuntimeError"
    assert read.result is None
    assert read.finished_at is not None


@pytest.mark.unit_tests
def test_get_analysis_of_another_task_or_unknown_id_raises_404(
    db_session: Session,
) -> None:
    repo = OnboardingAnalysisRepository(db_session)
    analysis_id = _created(repo)

    with pytest.raises(HTTPException) as exc_info:
        repo.get_analysis("another-task", analysis_id)
    assert exc_info.value.status_code == 404

    with pytest.raises(HTTPException) as exc_info:
        repo.get_analysis(TASK_ID, str(uuid4()))
    assert exc_info.value.status_code == 404


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "status",
    [OnboardingAnalysisStatus.QUEUED, OnboardingAnalysisStatus.RUNNING],
)
def test_an_unfinished_analysis_unchanged_too_long_is_read_as_failed(
    db_session: Session,
    status: OnboardingAnalysisStatus,
) -> None:
    repo = OnboardingAnalysisRepository(db_session)
    analysis_id = _created(repo)
    db_analysis = db_session.get(DatabaseOnboardingAnalysis, analysis_id)
    assert db_analysis is not None
    db_analysis.status = status
    db_analysis.updated_at = datetime.now() - STALE_AFTER * 2
    db_session.commit()

    read = repo.get_analysis(TASK_ID, analysis_id)

    assert read.status == OnboardingAnalysisStatus.FAILED
    assert read.error_type == ANALYSIS_LOST
    assert read.finished_at is not None
    # The mark is stored, not only returned.
    db_session.expire_all()
    stored = db_session.get(DatabaseOnboardingAnalysis, analysis_id)
    assert stored is not None
    assert stored.status == OnboardingAnalysisStatus.FAILED.value


@pytest.mark.unit_tests
def test_an_unfinished_analysis_that_changed_recently_is_left_as_it_is(
    db_session: Session,
) -> None:
    repo = OnboardingAnalysisRepository(db_session)
    analysis_id = _created(repo)
    repo.mark_running(analysis_id)

    read = repo.get_analysis(TASK_ID, analysis_id)

    assert read.status == OnboardingAnalysisStatus.RUNNING
    assert read.error_type is None


@pytest.mark.unit_tests
def test_a_finished_analysis_is_never_read_as_lost(db_session: Session) -> None:
    repo = OnboardingAnalysisRepository(db_session)
    analysis_id = _created(repo)
    repo.mark_completed(analysis_id, OnboardingAnalysisResult.model_validate(RESULT))
    db_analysis = db_session.get(DatabaseOnboardingAnalysis, analysis_id)
    assert db_analysis is not None
    db_analysis.updated_at = datetime.now() - STALE_AFTER * 2
    db_session.commit()

    read = repo.get_analysis(TASK_ID, analysis_id)

    assert read.status == OnboardingAnalysisStatus.COMPLETED
    assert read.error_type is None


@pytest.mark.unit_tests
def test_a_lost_run_is_noticed_within_minutes() -> None:
    assert STALE_AFTER == timedelta(minutes=30)


@pytest.mark.unit_tests
def test_an_analysis_read_as_lost_stays_failed(db_session: Session) -> None:
    repo = OnboardingAnalysisRepository(db_session)
    analysis_id = _created(repo)
    repo.mark_running(analysis_id)
    db_analysis = db_session.get(DatabaseOnboardingAnalysis, analysis_id)
    assert db_analysis is not None
    db_analysis.updated_at = datetime.now() - STALE_AFTER * 2
    db_session.commit()
    assert repo.get_analysis(TASK_ID, analysis_id).error_type == ANALYSIS_LOST

    # The run that was read as lost reports in after all.
    repo.mark_running(analysis_id)
    repo.mark_completed(analysis_id, OnboardingAnalysisResult.model_validate(RESULT))
    repo.mark_failed(analysis_id, "RuntimeError")

    read = repo.get_analysis(TASK_ID, analysis_id)
    assert read.status == OnboardingAnalysisStatus.FAILED
    assert read.error_type == ANALYSIS_LOST
    assert read.result is None


@pytest.mark.unit_tests
def test_a_completed_analysis_is_never_marked_again(db_session: Session) -> None:
    repo = OnboardingAnalysisRepository(db_session)
    analysis_id = _created(repo)
    result = OnboardingAnalysisResult.model_validate(RESULT)
    repo.mark_completed(analysis_id, result)

    repo.mark_failed(analysis_id, "RuntimeError")
    repo.mark_running(analysis_id)

    read = repo.get_analysis(TASK_ID, analysis_id)
    assert read.status == OnboardingAnalysisStatus.COMPLETED
    assert read.result == result
    assert read.error_type is None


@pytest.mark.unit_tests
def test_progress_written_after_a_stale_read_keeps_the_run_alive(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = OnboardingAnalysisRepository(db_session)
    analysis_id = _created(repo)
    repo.mark_running(analysis_id)
    db_analysis = db_session.get(DatabaseOnboardingAnalysis, analysis_id)
    assert db_analysis is not None
    db_analysis.updated_at = datetime.now() - STALE_AFTER * 2
    db_session.commit()
    read_stale = repo._get_db_analysis

    def read_then_worker_reports(*args: object, **kwargs: object) -> object:
        stale = read_stale(*args, **kwargs)
        worker_session = override_get_db_session()
        OnboardingAnalysisRepository(worker_session).add_progress(
            analysis_id,
            "Reading your agent's traces.",
            "info",
        )
        worker_session.close()
        return stale

    monkeypatch.setattr(repo, "_get_db_analysis", read_then_worker_reports)

    read = repo.get_analysis(TASK_ID, analysis_id)

    assert read.status == OnboardingAnalysisStatus.RUNNING
    assert read.error_type is None


@pytest.mark.unit_tests
def test_a_run_that_keeps_touching_is_not_read_as_lost(db_session: Session) -> None:
    repo = OnboardingAnalysisRepository(db_session)
    analysis_id = _created(repo)
    repo.mark_running(analysis_id)
    repo.add_progress(analysis_id, "Reading your agent's traces.", "info")
    # Its last line was said longer ago than a lost run is given.
    db_analysis = db_session.get(DatabaseOnboardingAnalysis, analysis_id)
    assert db_analysis is not None
    db_analysis.updated_at = datetime.now() - STALE_AFTER * 2
    db_session.commit()

    # A round of its tool loop starts.
    repo.touch(analysis_id)

    read = repo.get_analysis(TASK_ID, analysis_id)
    assert read.status == OnboardingAnalysisStatus.RUNNING
    assert read.error_type is None
    # A touch says no line.
    assert [said.line for said in read.progress] == ["Reading your agent's traces."]


@pytest.mark.unit_tests
@pytest.mark.parametrize("finished", ["completed", "failed", "lost"])
def test_a_touch_never_revives_a_finished_run(
    db_session: Session,
    finished: str,
) -> None:
    repo = OnboardingAnalysisRepository(db_session)
    analysis_id = _created(repo)
    repo.mark_running(analysis_id)
    if finished == "completed":
        repo.mark_completed(
            analysis_id,
            OnboardingAnalysisResult.model_validate(RESULT),
        )
    elif finished == "failed":
        repo.mark_failed(analysis_id, "RuntimeError")
    db_analysis = db_session.get(DatabaseOnboardingAnalysis, analysis_id)
    assert db_analysis is not None
    db_analysis.updated_at = datetime.now() - STALE_AFTER * 2
    db_session.commit()
    before = repo.get_analysis(TASK_ID, analysis_id)
    assert before.status != OnboardingAnalysisStatus.RUNNING

    repo.touch(analysis_id)

    read = repo.get_analysis(TASK_ID, analysis_id)
    assert read.status == before.status
    assert read.error_type == before.error_type
    assert read.updated_at == before.updated_at


@pytest.mark.unit_tests
def test_a_touch_through_the_jobs_logger_keeps_the_run_alive_with_no_line(
    db_session: Session,
) -> None:
    repo = OnboardingAnalysisRepository(db_session)
    analysis_id = _created(repo)
    repo.mark_running(analysis_id)
    progress = Progress(progress_logger(analysis_id))
    progress.say("Reading your agent's traces.")
    db_analysis = db_session.get(DatabaseOnboardingAnalysis, analysis_id)
    assert db_analysis is not None
    db_analysis.updated_at = datetime.now() - STALE_AFTER * 2
    db_session.commit()

    progress.touch()

    db_session.expire_all()
    read = repo.get_analysis(TASK_ID, analysis_id)
    assert read.status == OnboardingAnalysisStatus.RUNNING
    assert [said.line for said in read.progress] == ["Reading your agent's traces."]
