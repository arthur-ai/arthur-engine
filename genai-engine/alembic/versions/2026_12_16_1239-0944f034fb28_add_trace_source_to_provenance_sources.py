"""add trace source to provenance sources

Revision ID: 0944f034fb28
Revises: a7c3e5b9d2f1
Create Date: 2026-12-16 12:39:55.562298

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision = "0944f034fb28"
down_revision = "a7c3e5b9d2f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "task_provenance_sources",
        sa.Column(
            "trace_source",
            sa.JSON().with_variant(
                postgresql.JSONB(astext_type=sa.Text()),
                "postgresql",
            ),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("task_provenance_sources", "trace_source")
