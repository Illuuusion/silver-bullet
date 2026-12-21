"""Link published content briefs to canonical content.

Revision ID: 0010_content_brief_published
Revises: 0009_content_brief_ready_status
"""

import sqlalchemy as sa
from alembic import op

revision = "0010_content_brief_published"
down_revision = "0009_content_brief_ready_status"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "content_briefs",
        sa.Column("published_content_item_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "content_brief_published_content_item",
        "content_briefs",
        "content_items",
        ["published_content_item_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.drop_constraint("content_brief_status", "content_briefs", type_="check")
    op.create_check_constraint(
        "content_brief_status",
        "content_briefs",
        "status IN ('draft', 'ready', 'published')",
    )


def downgrade() -> None:
    op.drop_constraint("content_brief_status", "content_briefs", type_="check")
    # Revision 0009 has no published representation, so rollback discards publication linkage.
    op.execute(
        "UPDATE content_briefs SET status = 'ready', published_content_item_id = NULL "
        "WHERE status = 'published'"
    )
    op.drop_constraint("content_brief_published_content_item", "content_briefs", type_="foreignkey")
    op.drop_column("content_briefs", "published_content_item_id")
    op.create_check_constraint(
        "content_brief_status",
        "content_briefs",
        "status IN ('draft', 'ready')",
    )
