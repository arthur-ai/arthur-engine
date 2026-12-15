"""add onboarding_analyses

Revision ID: a7c3e5b9d2f1
Revises: d91f4b7a2c63
Create Date: 2026-12-12 12:00:00.000000

Stores each onboarding analysis: its state, every line it said in order, and its result
or, when it failed, the type of the error only. An analysis of traces sent with the
request, for an agent whose traces are in another tool, has no task: its task_id is NULL.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "a7c3e5b9d2f1"
down_revision = "d91f4b7a2c63"
branch_labels = None
depends_on = None

TABLE = "onboarding_analyses"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("task_id", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("progress", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("error_type", sa.String(), nullable=True),
        sa.Column("created_at", sa.TIMESTAMP(), nullable=False),
        sa.Column("updated_at", sa.TIMESTAMP(), nullable=False),
        sa.Column("finished_at", sa.TIMESTAMP(), nullable=True),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_onboarding_analyses_id"),
        TABLE,
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_onboarding_analyses_task_id"),
        TABLE,
        ["task_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_onboarding_analyses_task_id"), table_name=TABLE)
    op.drop_index(op.f("ix_onboarding_analyses_id"), table_name=TABLE)
    op.drop_table(TABLE)
