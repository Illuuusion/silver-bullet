"""Consolidate the canonical provider-neutral media asset lifecycle.

Revision ID: 0024_canonical_media_asset
Revises: 0023_metric_horizon_collection_attempt
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0024_canonical_media_asset"
down_revision: str | None = "0023_metric_horizon_collection_attempt"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # `content_assets` was never reachable from application code. Refuse to discard
    # an unexpected deployment's rows rather than silently guessing missing checksums,
    # sizes, or lifecycle state during this schema-only consolidation.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM content_assets) THEN
                RAISE EXCEPTION
                    'content_assets contains rows; migrate them explicitly before revision 0024';
            END IF;
        END $$;
        """
    )
    op.drop_table("content_assets")

    op.add_column("content_media_assets", sa.Column("source_url", sa.String(length=2048)))
    op.add_column(
        "content_media_assets",
        sa.Column(
            "acquisition_state",
            sa.String(length=32),
            server_default="stored",
            nullable=False,
        ),
    )
    op.add_column("content_media_assets", sa.Column("width", sa.Integer()))
    op.add_column("content_media_assets", sa.Column("height", sa.Integer()))
    op.add_column(
        "content_media_assets", sa.Column("duration_seconds", sa.Numeric(precision=10, scale=3))
    )
    op.add_column(
        "content_media_assets",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.alter_column("content_media_assets", "storage_key", nullable=True)
    op.alter_column("content_media_assets", "content_type", nullable=True)
    op.alter_column("content_media_assets", "byte_size", nullable=True)
    op.alter_column("content_media_assets", "sha256", nullable=True)
    op.drop_constraint("content_media_asset_kind", "content_media_assets", type_="check")
    op.create_check_constraint(
        "content_media_asset_kind",
        "content_media_assets",
        "media_kind IN ('video', 'image', 'audio')",
    )
    op.create_check_constraint(
        "content_media_asset_acquisition_state",
        "content_media_assets",
        "acquisition_state IN ('referenced', 'stored')",
    )
    op.create_check_constraint(
        "content_media_asset_storage_identity",
        "content_media_assets",
        "(acquisition_state = 'referenced' AND source_url IS NOT NULL) OR "
        "(acquisition_state = 'stored' AND storage_key IS NOT NULL "
        "AND content_type IS NOT NULL AND byte_size IS NOT NULL AND sha256 IS NOT NULL)",
    )
    op.create_unique_constraint(
        "content_media_asset_source_reference",
        "content_media_assets",
        ["content_item_id", "media_kind", "source_url"],
    )
    op.alter_column("content_media_assets", "acquisition_state", server_default=None)


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM content_media_assets
                WHERE acquisition_state <> 'stored'
                   OR media_kind = 'audio'
                   OR source_url IS NOT NULL
                   OR storage_key IS NULL
                   OR content_type IS NULL
                   OR byte_size IS NULL
                   OR sha256 IS NULL
                   OR width IS NOT NULL
                   OR height IS NOT NULL
                   OR duration_seconds IS NOT NULL
                   OR updated_at IS DISTINCT FROM created_at
            ) THEN
                RAISE EXCEPTION
                    'cannot downgrade 0024 while canonical-only media data exists';
            END IF;
        END $$;
        """
    )
    op.drop_constraint(
        "content_media_asset_source_reference", "content_media_assets", type_="unique"
    )
    op.drop_constraint(
        "content_media_asset_storage_identity", "content_media_assets", type_="check"
    )
    op.drop_constraint(
        "content_media_asset_acquisition_state", "content_media_assets", type_="check"
    )
    op.drop_constraint("content_media_asset_kind", "content_media_assets", type_="check")
    op.create_check_constraint(
        "content_media_asset_kind", "content_media_assets", "media_kind IN ('video', 'image')"
    )
    op.drop_column("content_media_assets", "updated_at")
    op.drop_column("content_media_assets", "duration_seconds")
    op.drop_column("content_media_assets", "height")
    op.drop_column("content_media_assets", "width")
    op.drop_column("content_media_assets", "acquisition_state")
    op.drop_column("content_media_assets", "source_url")
    op.alter_column("content_media_assets", "sha256", nullable=False)
    op.alter_column("content_media_assets", "byte_size", nullable=False)
    op.alter_column("content_media_assets", "content_type", nullable=False)
    op.alter_column("content_media_assets", "storage_key", nullable=False)
    op.create_table(
        "content_assets",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("content_item_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("source_url", sa.String(length=2048), nullable=False),
        sa.Column("storage_key", sa.String(length=1024)),
        sa.Column("media_type", sa.String(length=255)),
        sa.Column("width", sa.Integer()),
        sa.Column("height", sa.Integer()),
        sa.Column("duration_seconds", sa.Numeric(precision=10, scale=3)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("kind IN ('video', 'thumbnail')", name="content_asset_kind"),
        sa.ForeignKeyConstraint(["content_item_id"], ["content_items.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("content_item_id", "kind", "source_url", name="content_asset_source"),
    )
