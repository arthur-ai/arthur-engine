"""Create pgvector extension

Revision ID: ef63dfc830d3
Revises: ae36d2222a3f
Create Date: 2023-07-18 15:25:20.487820

This used to install the pgvector extension when CHAT_ENABLED was set. The chat
application is removed (see d91f4b7a2c63), so a new database never needs the
extension and this revision only keeps the migration chain intact.
"""

# revision identifiers, used by Alembic.
revision = "ef63dfc830d3"
down_revision = "ae36d2222a3f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
