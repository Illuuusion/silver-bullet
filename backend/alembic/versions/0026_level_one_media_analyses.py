"""Durable typed Level-1 video, audio, and visual OCR analyses."""

import sqlalchemy as sa
from alembic import op

revision = "0026_level_one_media_analyses"
down_revision = "0025_transcript_stt_foundation"
branch_labels = None
depends_on = None


def _source_columns() -> list[sa.Column]:
    return [
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "media_asset_id",
            sa.Uuid(),
            sa.ForeignKey("content_media_assets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "content_video_analyses",
        *_source_columns(),
        sa.Column("measurement_version", sa.Integer(), nullable=False),
        sa.Column("config_version", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("duration_seconds", sa.Numeric(), nullable=True),
        sa.Column("width", sa.Integer()),
        sa.Column("height", sa.Integer()),
        sa.Column("frame_rate", sa.String(64)),
        sa.Column("has_video_stream", sa.Boolean(), nullable=False),
        sa.Column("has_audio_stream", sa.Boolean(), nullable=False),
        sa.Column("cut_count", sa.Integer(), nullable=False),
        sa.Column("cuts_per_minute", sa.Numeric()),
        sa.UniqueConstraint(
            "media_asset_id",
            "source_sha256",
            "schema_version",
            "measurement_version",
            "config_version",
            name="content_video_analysis_identity",
        ),
        sa.CheckConstraint(
            "schema_version > 0 AND measurement_version > 0", name="content_video_analysis_versions"
        ),
        sa.CheckConstraint(
            "status IN ('observed', 'no_video')", name="content_video_analysis_status"
        ),
        sa.CheckConstraint("cut_count >= 0", name="content_video_analysis_cut_count"),
        sa.CheckConstraint(
            "(status = 'observed' AND has_video_stream) OR "
            "(status = 'no_video' AND NOT has_video_stream AND width IS NULL "
            "AND height IS NULL AND frame_rate IS NULL AND cut_count = 0 "
            "AND cuts_per_minute IS NULL)",
            name="content_video_analysis_shape",
        ),
    )
    op.create_table(
        "content_audio_analyses",
        *_source_columns(),
        sa.Column("measurement_version", sa.Integer(), nullable=False),
        sa.Column("config_version", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("audio_duration_seconds", sa.Numeric()),
        sa.Column("rms_dbfs", sa.Numeric()),
        sa.Column("peak_dbfs", sa.Numeric()),
        sa.Column("silence_fraction", sa.Numeric()),
        sa.Column("active_audio_fraction", sa.Numeric()),
        sa.UniqueConstraint(
            "media_asset_id",
            "source_sha256",
            "schema_version",
            "measurement_version",
            "config_version",
            name="content_audio_analysis_identity",
        ),
        sa.CheckConstraint(
            "schema_version > 0 AND measurement_version > 0", name="content_audio_analysis_versions"
        ),
        sa.CheckConstraint(
            "status IN ('observed', 'no_audio')", name="content_audio_analysis_status"
        ),
        sa.CheckConstraint(
            "(status = 'no_audio' AND audio_duration_seconds IS NULL AND rms_dbfs IS NULL "
            "AND peak_dbfs IS NULL AND silence_fraction IS NULL AND active_audio_fraction IS NULL) "
            "OR (status = 'observed' AND audio_duration_seconds IS NOT NULL "
            "AND silence_fraction IS NOT NULL AND active_audio_fraction IS NOT NULL)",
            name="content_audio_analysis_shape",
        ),
        sa.CheckConstraint(
            "audio_duration_seconds IS NULL OR audio_duration_seconds > 0",
            name="content_audio_analysis_duration",
        ),
        sa.CheckConstraint(
            "silence_fraction IS NULL OR (silence_fraction >= 0 AND silence_fraction <= 1)",
            name="content_audio_analysis_silence",
        ),
        sa.CheckConstraint(
            "active_audio_fraction IS NULL OR "
            "(active_audio_fraction >= 0 AND active_audio_fraction <= 1)",
            name="content_audio_analysis_active",
        ),
    )
    op.create_table(
        "content_visual_ocr_analyses",
        *_source_columns(),
        sa.Column("frame_sampling_version", sa.Integer(), nullable=False),
        sa.Column("ocr_version", sa.Integer(), nullable=False),
        sa.Column("ocr_runtime_id", sa.String(255), nullable=False),
        sa.Column("ocr_config_version", sa.String(64), nullable=False),
        sa.Column("language", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.UniqueConstraint(
            "media_asset_id",
            "source_sha256",
            "schema_version",
            "frame_sampling_version",
            "ocr_version",
            "ocr_runtime_id",
            "ocr_config_version",
            "language",
            name="content_visual_ocr_analysis_identity",
        ),
        sa.CheckConstraint(
            "schema_version > 0 AND frame_sampling_version > 0 AND ocr_version > 0",
            name="content_visual_ocr_analysis_versions",
        ),
        sa.CheckConstraint(
            "status IN ('observed', 'no_video')", name="content_visual_ocr_analysis_status"
        ),
    )
    op.create_table(
        "content_visual_ocr_frames",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "ocr_analysis_id",
            sa.Uuid(),
            sa.ForeignKey("content_visual_ocr_analyses.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("requested_timestamp_seconds", sa.Numeric(), nullable=False),
        sa.Column("recognized_text", sa.String(), nullable=False),
        sa.CheckConstraint("ordinal >= 0", name="content_visual_ocr_frame_ordinal"),
        sa.CheckConstraint(
            "requested_timestamp_seconds >= 0", name="content_visual_ocr_frame_timestamp"
        ),
        sa.CheckConstraint(
            "char_length(recognized_text) <= 2000", name="ocr_frame_text_chars"
        ),
        sa.CheckConstraint(
            "octet_length(recognized_text) <= 4000", name="ocr_frame_text_bytes"
        ),
        sa.UniqueConstraint("ocr_analysis_id", "ordinal", name="content_visual_ocr_frame_order"),
    )


def downgrade() -> None:
    connection = op.get_bind()
    for table in (
        "content_video_analyses",
        "content_audio_analyses",
        "content_visual_ocr_analyses",
    ):
        if connection.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table})")):
            raise RuntimeError("cannot downgrade while Level-1 media analyses exist")
    op.drop_table("content_visual_ocr_frames")
    op.drop_table("content_visual_ocr_analyses")
    op.drop_table("content_audio_analyses")
    op.drop_table("content_video_analyses")
