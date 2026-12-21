"""Allow ready content briefs.

Revision ID: 0009_content_brief_ready_status
Revises: 0008_content_brief
"""

from alembic import op

revision = "0009_content_brief_ready_status"
down_revision = "0008_content_brief"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("content_brief_status", "content_briefs", type_="check")
    op.create_check_constraint(
        "content_brief_status",
        "content_briefs",
        "status IN ('draft', 'ready')",
    )


def downgrade() -> None:
    op.drop_constraint("content_brief_status", "content_briefs", type_="check")
    # Revision 0008 cannot represent readiness, so rollback intentionally discards it.
    op.execute("UPDATE content_briefs SET status = 'draft' WHERE status = 'ready'")
    op.create_check_constraint(
        "content_brief_status",
        "content_briefs",
        "status IN ('draft')",
    )
