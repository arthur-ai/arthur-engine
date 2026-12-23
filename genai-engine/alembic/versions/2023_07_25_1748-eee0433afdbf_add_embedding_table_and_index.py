"""add embedding table and index

Revision ID: eee0433afdbf
Revises: ef63dfc830d3
Create Date: 2023-07-25 17:48:00.910876

The embedding column used to be a pgvector column with an ivfflat index when the
extension was installed. The table is dropped again by d91f4b7a2c63, so a new
database gets the plain text column and never needs the extension.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "eee0433afdbf"
down_revision = "ef63dfc830d3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "embeddings",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("document_id", sa.String(), nullable=False),
        sa.Column("text", sa.String(), nullable=False),
        sa.Column("seq_num", sa.Integer(), nullable=False),
        sa.Column("embedding", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_embeddings_document_id"),
        "embeddings",
        ["document_id"],
        unique=False,
    )


def downgrade() -> None:
    # dropping the table drops every index on it, the old vector index included
    op.drop_table("embeddings")
