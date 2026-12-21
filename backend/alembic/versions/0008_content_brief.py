"""Add creator-owned draft content briefs.

Revision ID: 0008_content_brief
Revises: 0007_content_feature_baseline
"""

import sqlalchemy as sa
from alembic import op

revision = "0008_content_brief"
down_revision = "0007_content_feature_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_briefs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("creator_id", sa.Uuid(), nullable=False),
        sa.Column("source_creator_profile_baseline_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("objective", sa.String(length=500), nullable=False),
        sa.Column("concept", sa.String(length=2000), nullable=False),
        sa.Column("hook", sa.String(length=500), nullable=False),
        sa.Column("intended_content_format", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("status IN ('draft')", name="content_brief_status"),
        sa.ForeignKeyConstraint(["creator_id"], ["creators.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["source_creator_profile_baseline_id"],
            ["creator_profile_baselines.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_content_briefs_creator_created",
        "content_briefs",
        ["creator_id", "created_at", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_content_briefs_creator_created", table_name="content_briefs")
    op.drop_table("content_briefs")
