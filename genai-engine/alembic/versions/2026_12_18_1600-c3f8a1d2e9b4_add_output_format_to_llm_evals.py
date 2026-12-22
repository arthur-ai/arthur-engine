"""add output format to llm evals

Revision ID: c3f8a1d2e9b4
Revises: e071c4d089ae
Create Date: 2026-12-18 16:00:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision = "c3f8a1d2e9b4"
down_revision = "e071c4d089ae"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "llm_evals",
        sa.Column(
            "output_format",
            postgresql.JSON(astext_type=sa.Text()),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("llm_evals", "output_format")
