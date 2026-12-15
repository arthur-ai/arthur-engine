"""drop the chat document and embedding tables

Revision ID: d91f4b7a2c63
Revises: c3e8a1f5d7b2
Create Date: 2026-12-14 12:00:00.000000

The chat application (document upload, embeddings, retrieval) is removed, so its
tables and settings go with it:

- inference_embeddings, embeddings and documents are dropped with their rows.
  Uploaded files stay in the bucket or container they were stored in.
- the chat task and document storage rows are deleted from configurations. The
  document storage rows can hold a storage connection string.
- the pgvector extension is dropped when this user is allowed to and nothing else
  in the database uses it. It was only ever installed for the embeddings table.

Downgrade recreates the three tables empty, with a text embedding column. Nothing
reads them, and neither their rows nor the extension come back.
"""

import logging

import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from alembic import op

# revision identifiers, used by Alembic.
revision = "d91f4b7a2c63"
down_revision = "c3e8a1f5d7b2"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic")

REMOVED_CONFIGURATIONS = (
    "chat_task_id",
    "document_storage_environment",
    "document_storage_bucket_name",
    "document_storage_assumable_role_arn",
    "document_storage_container_name",
    "document_storage_connection_string",
)


def upgrade() -> None:
    op.drop_table("inference_embeddings", if_exists=True)
    op.drop_table("embeddings", if_exists=True)
    op.drop_table("documents", if_exists=True)

    op.execute(
        sa.text("DELETE FROM configurations WHERE name IN :names").bindparams(
            sa.bindparam("names", value=REMOVED_CONFIGURATIONS, expanding=True),
        ),
    )

    _drop_vector_extension()


def _drop_vector_extension() -> None:
    connection = op.get_bind()
    installed = connection.execute(
        sa.text("SELECT 1 FROM pg_extension WHERE extname = 'vector'"),
    ).fetchone()
    if not installed:
        return
    # Dropping it needs ownership of the extension, which this user often lacks (on
    # RDS and Aurora only an rds_superuser can install it), and fails while another
    # object in the database depends on it. Neither is a reason to stop the upgrade:
    # the savepoint keeps a refused drop from aborting the migration transaction.
    try:
        with connection.begin_nested():
            connection.execute(sa.text("DROP EXTENSION vector"))
    except DBAPIError as e:
        logger.warning(
            "Left the pgvector extension installed, the engine no longer uses it: %s",
            str(e.orig).strip(),
        )


def downgrade() -> None:
    op.create_table(
        "documents",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("type", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("path", sa.String(), nullable=False),
        sa.Column("is_global", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        if_not_exists=True,
    )
    op.create_table(
        "embeddings",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("document_id", sa.String(), nullable=False),
        sa.Column("text", sa.String(), nullable=False),
        sa.Column("seq_num", sa.Integer(), nullable=False),
        sa.Column("embedding", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"]),
        sa.PrimaryKeyConstraint("id"),
        if_not_exists=True,
    )
    op.create_index(
        op.f("ix_embeddings_document_id"),
        "embeddings",
        ["document_id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_table(
        "inference_embeddings",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("inference_id", sa.String(), nullable=False),
        sa.Column("embedding_id", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["embedding_id"], ["embeddings.id"]),
        sa.ForeignKeyConstraint(["inference_id"], ["inferences.id"]),
        sa.PrimaryKeyConstraint("id"),
        if_not_exists=True,
    )
    op.create_index(
        op.f("ix_inference_embeddings_id"),
        "inference_embeddings",
        ["id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        op.f("ix_inference_embeddings_inference_id"),
        "inference_embeddings",
        ["inference_id"],
        unique=False,
        if_not_exists=True,
    )
