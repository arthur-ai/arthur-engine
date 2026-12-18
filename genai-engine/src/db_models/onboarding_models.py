import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, ForeignKey, String
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import text
from sqlalchemy.types import TIMESTAMP

from db_models.base import Base
from schemas.onboarding_schemas import OnboardingAnalysisStatus


class DatabaseOnboardingSubmission(Base):
    __tablename__ = "onboarding_submissions"

    id: Mapped[uuid.UUID] = mapped_column(
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    form_variant: Mapped[str | None] = mapped_column(String, nullable=True)
    form_data: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )


class DatabaseOnboardingAnalysis(Base):
    """One onboarding analysis of a task, or of traces sent with the request when the
    agent's traces are in another tool (no task), run in the background: its state,
    every line it said in order, and its result once it ends."""

    __tablename__ = "onboarding_analyses"

    id: Mapped[str] = mapped_column(String, primary_key=True, index=True)
    # None for an analysis of traces sent with the request.
    task_id: Mapped[str | None] = mapped_column(
        String,
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    status: Mapped[OnboardingAnalysisStatus] = mapped_column(
        String,
        nullable=False,
        default=OnboardingAnalysisStatus.QUEUED.value,
    )
    # Every line the analysis said, in order: each a `line` and its `level` (info or
    # warning). Kept whole so a reader that asks every few seconds misses none.
    progress: Mapped[list[dict[str, str]]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    # The OnboardingAnalysisResult, once the analysis has completed.
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # When it failed, the type of the error only: a message can quote the traces read.
    error_type: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP,
        default=datetime.now,
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP,
        default=datetime.now,
        nullable=False,
    )
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP, nullable=True)
