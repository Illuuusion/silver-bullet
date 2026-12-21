"""Session and generation fenced OAuth completion receipt (no state/code/token).

Revision ID: 0057
Revises: 0056
"""

import sqlalchemy as sa
from alembic import op

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("content_media_assets", sa.Column("preview_source", sa.String(32)))
    op.add_column(
        "recent_content_imports",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.clock_timestamp(),
            nullable=False,
        ),
    )
    op.add_column("social_connections", sa.Column("oauth_operation_hash", sa.String(64)))
    op.add_column("social_connections", sa.Column("oauth_session_id", sa.Uuid()))
    op.add_column("social_connections", sa.Column("oauth_generation", sa.Integer()))


def downgrade() -> None:
    op.drop_column("content_media_assets", "preview_source")
    op.drop_column("recent_content_imports", "updated_at")
    op.drop_column("social_connections", "oauth_generation")
    op.drop_column("social_connections", "oauth_session_id")
    op.drop_column("social_connections", "oauth_operation_hash")
