"""Add immutable creator feature/performance pattern artifacts.

Revision ID: 0022_feature_performance
Revises: 0021_strategy_draft
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0022_feature_performance"
down_revision = "0021_strategy_draft"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "creator_feature_performance_patterns",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("creator_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.String(length=32), nullable=False),
        sa.Column("analysis_version", sa.String(length=64), nullable=False),
        sa.Column("evidence", postgresql.JSONB(), nullable=False),
        sa.Column("lineage", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["creator_id"], ["creators.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "creator_id", "version", name="creator_feature_performance_pattern_version"
        ),
    )


def downgrade() -> None:
    op.drop_table("creator_feature_performance_patterns")
