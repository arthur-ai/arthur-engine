"""add onboarding_analyses

Revision ID: f2b7d4c9e1a6
Revises: c3e8a1f5d7b2
Create Date: 2026-12-09 12:00:00.000000

Stores each onboarding analysis of a task, which now runs in the background: started
by one request and read by later ones. A row holds the run's state, every line it
said in order, and its result or, when it failed, the type of the error only.

The table and its index are created only when missing, and dropped only when present,
so the revision can be run again over a database that already has them.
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
        if_not_exists=True,
    )
    op.create_index(
        op.f("ix_onboarding_analyses_id"),
        TABLE,
        ["id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        op.f("ix_onboarding_analyses_task_id"),
        TABLE,
        ["task_id"],
        unique=False,
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_onboarding_analyses_task_id"),
        table_name=TABLE,
        if_exists=True,
    )
    op.drop_index(op.f("ix_onboarding_analyses_id"), table_name=TABLE, if_exists=True)
    op.drop_table(TABLE, if_exists=True)
