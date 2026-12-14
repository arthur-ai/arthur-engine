"""onboarding_analyses without a task

Revision ID: a7c3e5b9d2f1
Revises: f2b7d4c9e1a6
Create Date: 2026-12-12 12:00:00.000000

An onboarding analysis of traces sent with the request, for an agent whose traces are
in another tool, has no task: its task_id is NULL.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "a7c3e5b9d2f1"
down_revision = "f2b7d4c9e1a6"
branch_labels = None
depends_on = None

TABLE = "onboarding_analyses"


def upgrade() -> None:
    op.alter_column(TABLE, "task_id", existing_type=sa.String(), nullable=True)


def downgrade() -> None:
    op.execute(f"DELETE FROM {TABLE} WHERE task_id IS NULL")
    op.alter_column(TABLE, "task_id", existing_type=sa.String(), nullable=False)
