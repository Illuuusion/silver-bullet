"""Bound Stage 9 transcript language probes and winner selection by partial indexes."""

import sqlalchemy as sa
from alembic import op

revision = "0046_representation_transcript_selection"
down_revision = "0045_reconciliation_due_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "representation_transcript_manual",
        "content_transcripts",
        ["media_asset_id", "language", sa.text("created_at DESC"), sa.text("id DESC")],
        postgresql_where=sa.text("origin = 'manual'"),
    )
    op.create_index(
        "representation_transcript_text_stt",
        "content_transcripts",
        [
            "media_asset_id",
            "language",
            sa.text("stt_version DESC"),
            sa.text("model_id DESC"),
            sa.text("config_version DESC"),
            sa.text("id DESC"),
        ],
        postgresql_where=sa.text("origin = 'stt' AND text <> ''"),
    )
    op.create_index(
        "representation_transcript_empty_stt",
        "content_transcripts",
        [
            "media_asset_id",
            sa.text("stt_version DESC"),
            sa.text("model_id DESC"),
            sa.text("config_version DESC"),
            sa.text("id DESC"),
        ],
        postgresql_where=sa.text("origin = 'stt' AND text = ''"),
    )


def downgrade() -> None:
    op.drop_index("representation_transcript_empty_stt", table_name="content_transcripts")
    op.drop_index("representation_transcript_text_stt", table_name="content_transcripts")
    op.drop_index("representation_transcript_manual", table_name="content_transcripts")
