"""Add immutable creator strategy proposals.

Revision ID: 0014_creator_strategy_proposal
Revises: 0013_brief_source_learning
"""

import sqlalchemy as sa
from alembic import op

revision = "0014_creator_strategy_proposal"
down_revision = "0013_brief_source_learning"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "creator_strategy_proposals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "creator_id",
            sa.Uuid(),
            sa.ForeignKey("creators.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "source_creator_profile_baseline_id",
            sa.Uuid(),
            sa.ForeignKey("creator_profile_baselines.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "source_outcome_learning_id",
            sa.Uuid(),
            sa.ForeignKey("content_brief_outcome_learnings.id", ondelete="RESTRICT"),
        ),
        sa.Column("hypothesis", sa.String(1000), nullable=False),
        sa.Column("recommended_action", sa.String(1000), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index(
        "creator_strategy_proposal_creator_created",
        "creator_strategy_proposals",
        ["creator_id", "created_at", "id"],
    )


def downgrade() -> None:
    op.drop_index(
        "creator_strategy_proposal_creator_created",
        table_name="creator_strategy_proposals",
    )
    op.drop_table("creator_strategy_proposals")
