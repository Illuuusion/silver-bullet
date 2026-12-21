"""Ordered cut timestamps for Stage 5 version 3 video analyses."""

import sqlalchemy as sa
from alembic import op

revision = "0027_video_cut_timestamps"
down_revision = "0026_level_one_media_analyses"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_video_cuts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "video_analysis_id",
            sa.Uuid(),
            sa.ForeignKey("content_video_analyses.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("timestamp_seconds", sa.Numeric(), nullable=False),
        sa.CheckConstraint("ordinal >= 0", name="content_video_cut_ordinal"),
        sa.CheckConstraint("timestamp_seconds >= 0", name="content_video_cut_timestamp"),
        sa.UniqueConstraint("video_analysis_id", "ordinal", name="content_video_cut_order"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM content_video_cuts)")):
        raise RuntimeError("cannot downgrade while video cut timestamps exist")
    op.drop_table("content_video_cuts")
