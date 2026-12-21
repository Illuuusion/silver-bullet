"""Persist immutable canonical outcome snapshots for published content briefs.

Revision ID: 0011_brief_outcome_snapshot
Revises: 0010_content_brief_published
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0011_brief_outcome_snapshot"
down_revision = "0010_content_brief_published"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_brief_outcome_snapshots",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("creator_id", sa.Uuid(), nullable=False),
        sa.Column("content_brief_id", sa.Uuid(), nullable=False),
        sa.Column("published_content_item_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.String(length=32), nullable=False),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["content_brief_id"], ["content_briefs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["creator_id"], ["creators.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["published_content_item_id"], ["content_items.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "content_brief_id", "version", name="content_brief_outcome_snapshot_version"
        ),
    )
    op.create_index(
        "content_brief_outcome_snapshot_brief_version",
        "content_brief_outcome_snapshots",
        ["content_brief_id", "version"],
    )


def downgrade() -> None:
    op.drop_index("content_brief_outcome_snapshot_brief_version", "content_brief_outcome_snapshots")
    op.drop_table("content_brief_outcome_snapshots")
