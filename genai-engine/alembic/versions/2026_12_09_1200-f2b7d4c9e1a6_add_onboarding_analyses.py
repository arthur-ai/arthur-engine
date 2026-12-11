"""add onboarding_analyses

Revision ID: f2b7d4c9e1a6
Revises: c3e8a1f5d7b2
Create Date: 2026-12-09 12:00:00.000000

Stores each onboarding analysis of a task: its state, every line it said in order, and
its result or, when it failed, the type of the error only.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "f2b7d4c9e1a6"
down_revision = "c3e8a1f5d7b2"
branch_labels = None
depends_on = None

TABLE = "onboarding_analyses"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("task_id", sa.String(), nullable=False),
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
