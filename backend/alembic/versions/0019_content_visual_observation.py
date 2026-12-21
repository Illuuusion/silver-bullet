"""Add immutable creator-authored content visual observations."""

import sqlalchemy as sa
from alembic import op

revision = "0019_content_visual_observation"
down_revision = "0018_content_transcript"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_visual_observations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("media_asset_id", sa.Uuid(), nullable=False),
        sa.Column("observed_at_ms", sa.Integer(), nullable=False),
        sa.Column("observation_kind", sa.String(length=64), nullable=False),
        sa.Column("observation", sa.String(length=1000), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["media_asset_id"], ["content_media_assets.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "media_asset_id",
            "observed_at_ms",
            "observation_kind",
            "sha256",
            name="content_visual_observation_idempotency",
        ),
    )
    op.create_index(
        "content_visual_observation_asset_timeline",
        "content_visual_observations",
        ["media_asset_id", "observed_at_ms", "id"],
    )


def downgrade() -> None:
    op.drop_index(
        "content_visual_observation_asset_timeline",
        table_name="content_visual_observations",
    )
    op.drop_table("content_visual_observations")
