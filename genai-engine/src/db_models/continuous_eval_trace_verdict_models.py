import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import TIMESTAMP, UUID, Float, ForeignKey, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from db_models.base import Base


class DatabaseContinuousEvalTraceVerdict(Base):
    """A continuous eval's verdict on a trace the engine judged but does not store.

    Not an agentic_annotations row: those reference trace_metadata, which holds no
    row for a trace kept in another tool. Holds results only, never trace content,
    so judging the same trace again returns this verdict without a judge call.
    """

    __tablename__ = "continuous_eval_trace_verdicts"

    continuous_eval_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("continuous_evals.id", ondelete="CASCADE"),
        primary_key=True,
    )
    eval_name: Mapped[str] = mapped_column(String, primary_key=True)
    eval_version: Mapped[int] = mapped_column(Integer, primary_key=True)
    trace_id: Mapped[str] = mapped_column(String, primary_key=True)

    task_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("tasks.id"),
        nullable=False,
        index=True,
    )
    org_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("organizations.id"),
        nullable=False,
        index=True,
    )

    run_status: Mapped[str] = mapped_column(String, nullable=False)
    annotation_score: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    annotation_description: Mapped[Optional[str]] = mapped_column(
        String,
        nullable=True,
    )
    cost: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    trace_start_time: Mapped[datetime] = mapped_column(
        TIMESTAMP,
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP,
        default=datetime.now,
        nullable=False,
    )
