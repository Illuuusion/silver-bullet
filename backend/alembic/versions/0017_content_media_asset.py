"""Add immutable canonical content media metadata.

Revision ID: 0017_content_media_asset
Revises: 0016_outbox_active_deduplication
"""

import sqlalchemy as sa
from alembic import op

revision = "0017_content_media_asset"
down_revision = "0016_outbox_active_deduplication"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_media_assets",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("content_item_id", sa.Uuid(), nullable=False),
        sa.Column("storage_key", sa.String(length=1024), nullable=False),
        sa.Column("media_kind", sa.String(length=32), nullable=False),
        sa.Column("content_type", sa.String(length=255), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("media_kind IN ('video', 'image')", name="content_media_asset_kind"),
        sa.ForeignKeyConstraint(["content_item_id"], ["content_items.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("content_item_id", "sha256", name="content_media_asset_item_sha256"),
    )
    op.create_index(
        "content_media_asset_item_created",
        "content_media_assets",
        ["content_item_id", "created_at", "id"],
    )


def downgrade() -> None:
    op.drop_index("content_media_asset_item_created", table_name="content_media_assets")
    op.drop_table("content_media_assets")
