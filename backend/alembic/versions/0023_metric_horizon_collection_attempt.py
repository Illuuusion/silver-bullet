"""Persist bounded publication-age metric collection attempts.

Revision ID: 0023_metric_horizon_collection_attempt
Revises: 0022_feature_performance
"""

import sqlalchemy as sa
from alembic import op

revision = "0023_metric_horizon_collection_attempt"
down_revision = "0022_feature_performance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "alembic_version",
        "version_num",
        existing_type=sa.String(length=32),
        type_=sa.String(length=64),
    )
    op.create_table(
        "metric_horizon_collection_attempts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("content_item_id", sa.Uuid(), nullable=False),
        sa.Column("horizon", sa.String(length=16), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["content_item_id"], ["content_items.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "content_item_id", "horizon", name="metric_horizon_collection_attempt_identity"
        ),
    )


def downgrade() -> None:
    op.drop_table("metric_horizon_collection_attempts")
