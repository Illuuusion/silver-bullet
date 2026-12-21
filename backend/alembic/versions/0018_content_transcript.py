"""Add immutable canonical content transcripts."""

import sqlalchemy as sa
from alembic import op

revision = "0018_content_transcript"
down_revision = "0017_content_media_asset"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_transcripts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("media_asset_id", sa.Uuid(), nullable=False),
        sa.Column("language", sa.String(length=32), nullable=False),
        sa.Column("text", sa.String(), nullable=False),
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
            "media_asset_id", "language", "sha256", name="content_transcript_asset_language_sha256"
        ),
    )
    op.create_index(
        "content_transcript_asset_created",
        "content_transcripts",
        ["media_asset_id", "created_at", "id"],
    )


def downgrade() -> None:
    op.drop_index("content_transcript_asset_created", table_name="content_transcripts")
    op.drop_table("content_transcripts")
