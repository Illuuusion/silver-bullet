"""Add immutable deterministic content feature baselines.

Revision ID: 0007_content_feature_baseline
Revises: 0006_creator_profile_baseline
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0007_content_feature_baseline"
down_revision = "0006_creator_profile_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_feature_baselines",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("content_item_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.String(length=32), nullable=False),
        sa.Column("features", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["content_item_id"], ["content_items.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("content_item_id", "version", name="content_feature_baseline_version"),
    )
    op.create_index(
        "ix_content_feature_baselines_content_created",
        "content_feature_baselines",
        ["content_item_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_content_feature_baselines_content_created",
        table_name="content_feature_baselines",
    )
    op.drop_table("content_feature_baselines")
