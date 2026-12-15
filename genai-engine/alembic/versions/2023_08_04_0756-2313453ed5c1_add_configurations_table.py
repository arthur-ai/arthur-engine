"""Add configurations table

Revision ID: 2313453ed5c1
Revises: eee0433afdbf
Create Date: 2023-08-04 07:56:35.854959

This also used to rename the pgvector index on embeddings. That index is no
longer created (see eee0433afdbf).
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "2313453ed5c1"
down_revision = "eee0433afdbf"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "configurations",
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("value", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("name"),
        sa.UniqueConstraint("name"),
    )


def downgrade() -> None:
    op.drop_table("configurations")
