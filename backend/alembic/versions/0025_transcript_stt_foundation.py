"""Extend canonical transcripts for versioned STT and ordered segments."""

import sqlalchemy as sa
from alembic import op

revision = "0025_transcript_stt_foundation"
down_revision = "0024_canonical_media_asset"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "content_transcripts",
        sa.Column("origin", sa.String(16), server_default="manual", nullable=False),
    )
    op.add_column("content_transcripts", sa.Column("stt_version", sa.Integer()))
    op.add_column("content_transcripts", sa.Column("model_id", sa.String(255)))
    op.add_column("content_transcripts", sa.Column("config_version", sa.String(64)))
    op.alter_column("content_transcripts", "language", existing_type=sa.String(32), nullable=True)
    op.drop_constraint(
        "content_transcript_asset_language_sha256", "content_transcripts", type_="unique"
    )
    op.create_check_constraint(
        "content_transcript_origin", "content_transcripts", "origin IN ('manual', 'stt')"
    )
    op.create_check_constraint(
        "content_transcript_provenance",
        "content_transcripts",
        "(origin = 'manual' AND language IS NOT NULL AND stt_version IS NULL "
        "AND model_id IS NULL AND config_version IS NULL) OR "
        "(origin = 'stt' AND stt_version > 0 AND model_id IS NOT NULL "
        "AND config_version IS NOT NULL AND (text = '' OR language IS NOT NULL))",
    )
    op.create_index(
        "content_transcript_manual_identity", "content_transcripts",
        ["media_asset_id", "language", "sha256"], unique=True,
        postgresql_where=sa.text("origin = 'manual'"),
    )
    op.create_index(
        "content_transcript_stt_identity", "content_transcripts",
        ["media_asset_id", "stt_version", "model_id", "config_version"], unique=True,
        postgresql_where=sa.text("origin = 'stt'"),
    )
    op.create_table(
        "content_transcript_segments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "transcript_id", sa.Uuid(),
            sa.ForeignKey("content_transcripts.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("start_seconds", sa.Numeric(10, 3), nullable=False),
        sa.Column("end_seconds", sa.Numeric(10, 3), nullable=False),
        sa.Column("text", sa.String(), nullable=False),
        sa.CheckConstraint("ordinal >= 0", name="content_transcript_segment_ordinal"),
        sa.CheckConstraint("start_seconds >= 0", name="content_transcript_segment_start"),
        sa.CheckConstraint("end_seconds >= start_seconds", name="content_transcript_segment_end"),
        sa.UniqueConstraint("transcript_id", "ordinal", name="content_transcript_segment_order"),
    )


def downgrade() -> None:
    connection = op.get_bind()
    generated_count = connection.scalar(
        sa.text("SELECT count(*) FROM content_transcripts WHERE origin = 'stt'")
    )
    segment_count = connection.scalar(sa.text("SELECT count(*) FROM content_transcript_segments"))
    if generated_count or segment_count:
        raise RuntimeError("cannot downgrade while generated transcripts or segments exist")
    op.drop_table("content_transcript_segments")
    op.drop_index("content_transcript_stt_identity", table_name="content_transcripts")
    op.drop_index("content_transcript_manual_identity", table_name="content_transcripts")
    op.drop_constraint("content_transcript_provenance", "content_transcripts", type_="check")
    op.drop_constraint("content_transcript_origin", "content_transcripts", type_="check")
    op.alter_column("content_transcripts", "language", existing_type=sa.String(32), nullable=False)
    op.drop_column("content_transcripts", "config_version")
    op.drop_column("content_transcripts", "model_id")
    op.drop_column("content_transcripts", "stt_version")
    op.drop_column("content_transcripts", "origin")
    op.create_unique_constraint(
        "content_transcript_asset_language_sha256", "content_transcripts",
        ["media_asset_id", "language", "sha256"],
    )
