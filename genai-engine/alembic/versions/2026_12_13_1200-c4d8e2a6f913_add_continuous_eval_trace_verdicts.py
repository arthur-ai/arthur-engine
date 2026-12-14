"""add continuous_eval_trace_verdicts

Revision ID: c4d8e2a6f913
Revises: c3e8a1f5d7b2
Create Date: 2026-12-13 12:00:00.000000

continuous_eval_trace_verdicts holds a continuous eval's verdict on a trace the
engine judged without storing it, keyed by eval, eval version and trace, so the
trace is never judged twice. agentic_annotations cannot hold these: its trace_id
references trace_metadata, which has no row for such a trace.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "c4d8e2a6f913"
down_revision = "c3e8a1f5d7b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "continuous_eval_trace_verdicts",
        sa.Column("continuous_eval_id", sa.UUID(), nullable=False),
        sa.Column("eval_name", sa.String(), nullable=False),
        sa.Column("eval_version", sa.Integer(), nullable=False),
        sa.Column("trace_id", sa.String(), nullable=False),
        sa.Column("task_id", sa.String(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("run_status", sa.String(), nullable=False),
        sa.Column("annotation_score", sa.Integer(), nullable=True),
        sa.Column("annotation_description", sa.String(), nullable=True),
        sa.Column("cost", sa.Float(), nullable=True),
        sa.Column("trace_start_time", sa.TIMESTAMP(), nullable=False),
        sa.Column("created_at", sa.TIMESTAMP(), nullable=False),
        sa.ForeignKeyConstraint(
            ["continuous_eval_id"],
            ["continuous_evals.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"]),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"]),
        sa.PrimaryKeyConstraint(
            "continuous_eval_id",
            "eval_name",
            "eval_version",
            "trace_id",
        ),
    )
    op.create_index(
        op.f("ix_continuous_eval_trace_verdicts_task_id"),
        "continuous_eval_trace_verdicts",
        ["task_id"],
    )
    op.create_index(
        op.f("ix_continuous_eval_trace_verdicts_org_id"),
        "continuous_eval_trace_verdicts",
        ["org_id"],
    )
    op.create_index(
        op.f("ix_continuous_eval_trace_verdicts_trace_start_time"),
        "continuous_eval_trace_verdicts",
        ["trace_start_time"],
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_continuous_eval_trace_verdicts_trace_start_time"),
        table_name="continuous_eval_trace_verdicts",
    )
    op.drop_index(
        op.f("ix_continuous_eval_trace_verdicts_org_id"),
        table_name="continuous_eval_trace_verdicts",
    )
    op.drop_index(
        op.f("ix_continuous_eval_trace_verdicts_task_id"),
        table_name="continuous_eval_trace_verdicts",
    )
    op.drop_table("continuous_eval_trace_verdicts")
