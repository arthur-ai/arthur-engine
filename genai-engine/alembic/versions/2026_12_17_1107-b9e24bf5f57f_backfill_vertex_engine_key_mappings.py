"""backfill vertex engine key mappings

Revision ID: b9e24bf5f57f
Revises: 0944f034fb28
Create Date: 2026-12-17 11:07:02.892057

"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "b9e24bf5f57f"
down_revision = "0944f034fb28"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Map each Vertex task's agent engine key, <project id>/<region>/<engine id>, to it
    op.execute(
        sa.text(
            """
            INSERT INTO service_name_task_mappings (service_name, task_id, key_kind, created_at)
            SELECT DISTINCT ON (engine_key) engine_key, id, 'service_name', now()
            FROM (
                SELECT id, created_at,
                    COALESCE(cs->'address'->>'instance', cs->>'gcp_project_id') || '/' ||
                    COALESCE(cs->'address'->>'scope', cs->>'gcp_region') || '/' ||
                    COALESCE(cs->'address'->>'resource_id', cs->>'gcp_reasoning_engine_id')
                        AS engine_key
                FROM (
                    SELECT id, created_at, task_metadata->'creation_source' AS cs
                    FROM tasks
                ) AS task_sources
                WHERE cs->>'vendor' = 'gcp_vertex'
                    OR cs->>'gcp_reasoning_engine_id' IS NOT NULL
            ) AS engine_keys
            WHERE engine_key IS NOT NULL
            ORDER BY engine_key, created_at
            ON CONFLICT (service_name, key_kind) DO NOTHING
            """,
        ),
    )


def downgrade() -> None:
    pass
