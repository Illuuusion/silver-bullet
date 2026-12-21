"""Immutable deterministic Level-2 content representation."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0029_content_representation"
down_revision = "0028_media_source_revision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_representations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "media_asset_id",
            sa.Uuid(),
            sa.ForeignKey("content_media_assets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("representation_version", sa.Integer(), nullable=False),
        sa.Column("input_sha256", sa.String(64), nullable=False),
        sa.Column(
            "video_analysis_id",
            sa.Uuid(),
            sa.ForeignKey("content_video_analyses.id"),
            nullable=False,
        ),
        sa.Column("transcript_id", sa.Uuid(), sa.ForeignKey("content_transcripts.id")),
        sa.Column("audio_analysis_id", sa.Uuid(), sa.ForeignKey("content_audio_analyses.id")),
        sa.Column("ocr_analysis_id", sa.Uuid(), sa.ForeignKey("content_visual_ocr_analyses.id")),
        sa.Column("duration_seconds", sa.Numeric(), nullable=False),
        sa.Column("evidence", JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint(
            "media_asset_id",
            "source_sha256",
            "representation_version",
            "input_sha256",
            name="content_representation_identity",
        ),
        sa.CheckConstraint(
            "schema_version = 1 AND representation_version = 1",
            name="content_representation_versions",
        ),
        sa.CheckConstraint("duration_seconds > 0", name="content_representation_duration"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM content_representations)")):
        raise RuntimeError("cannot downgrade while content representations exist")
    op.drop_table("content_representations")
