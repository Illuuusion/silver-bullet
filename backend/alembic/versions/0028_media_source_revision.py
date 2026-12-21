"""Track provider reference rotation across acquisition I/O."""

import sqlalchemy as sa
from alembic import op

revision = "0028_media_source_revision"
down_revision = "0027_video_cut_timestamps"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "content_media_assets",
        sa.Column("source_revision", sa.Integer(), server_default="1", nullable=False),
    )
    op.create_check_constraint(
        "content_media_asset_source_revision_positive",
        "content_media_assets",
        "source_revision > 0",
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM content_media_assets WHERE source_revision > 1)")
    ):
        raise RuntimeError("cannot downgrade while rotated media source revisions exist")
    op.drop_constraint(
        "content_media_asset_source_revision_positive", "content_media_assets", type_="check"
    )
    op.drop_column("content_media_assets", "source_revision")
