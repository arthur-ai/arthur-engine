"""reseed onboarding analysis prompts

Revision ID: e071c4d089ae
Revises: b9e24bf5f57f
Create Date: 2026-12-18 15:43:55.706532

"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "e071c4d089ae"
down_revision = "b9e24bf5f57f"
branch_labels = None
depends_on = None

ARTHUR_SYSTEM_TASK_ID = "fcba8383-55ce-42ec-a5c3-528f3492ea8a"
RESEEDED_PROMPTS = ("onboarding_agent", "onboarding_trace_reader")


def upgrade() -> None:
    # Untag Arthur's seeded version 1 so startup seeds the current version; a version
    # a user saved is 2 or later and stays production
    op.execute(
        sa.text(
            """
            DELETE FROM agentic_prompt_version_tags
            WHERE task_id = :task_id
                AND name IN :names
                AND version = 1
                AND tag = 'production'
            """,
        ).bindparams(
            sa.bindparam("names", expanding=True),
            task_id=ARTHUR_SYSTEM_TASK_ID,
            names=list(RESEEDED_PROMPTS),
        ),
    )


def downgrade() -> None:
    # Point production back at version 1 for each prompt that has one
    op.execute(
        sa.text(
            """
            DELETE FROM agentic_prompt_version_tags AS t
            WHERE t.task_id = :task_id
                AND t.name IN :names
                AND t.tag = 'production'
                AND EXISTS (
                    SELECT 1 FROM agentic_prompts p
                    WHERE p.task_id = t.task_id AND p.name = t.name AND p.version = 1
                )
            """,
        ).bindparams(
            sa.bindparam("names", expanding=True),
            task_id=ARTHUR_SYSTEM_TASK_ID,
            names=list(RESEEDED_PROMPTS),
        ),
    )
    op.execute(
        sa.text(
            """
            INSERT INTO agentic_prompt_version_tags (task_id, name, version, tag)
            SELECT task_id, name, 1, 'production'
            FROM agentic_prompts
            WHERE task_id = :task_id AND name IN :names AND version = 1
            """,
        ).bindparams(
            sa.bindparam("names", expanding=True),
            task_id=ARTHUR_SYSTEM_TASK_ID,
            names=list(RESEEDED_PROMPTS),
        ),
    )
