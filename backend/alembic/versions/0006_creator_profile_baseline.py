"""Add immutable deterministic creator profile baselines.

Revision ID: 0006_creator_profile_baseline
Revises: 0005_social_account_sync_state
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0006_creator_profile_baseline"
down_revision = "0005_social_account_sync_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "creator_profile_baselines",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("creator_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.String(length=32), nullable=False),
        sa.Column("evidence", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["creator_id"], ["creators.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("creator_id", "version", name="creator_profile_baseline_version"),
    )
    op.create_index(
        "ix_creator_profile_baselines_creator_created",
        "creator_profile_baselines",
        ["creator_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_creator_profile_baselines_creator_created",
        table_name="creator_profile_baselines",
    )
    op.drop_table("creator_profile_baselines")
