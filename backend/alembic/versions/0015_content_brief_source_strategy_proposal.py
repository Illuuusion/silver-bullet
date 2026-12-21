"""Allow content briefs to retain source strategy proposal provenance.

Revision ID: 0015_brief_source_proposal
Revises: 0014_creator_strategy_proposal
"""

import sqlalchemy as sa
from alembic import op

revision = "0015_brief_source_proposal"
down_revision = "0014_creator_strategy_proposal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "content_briefs",
        sa.Column("source_strategy_proposal_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "content_brief_source_strategy_proposal",
        "content_briefs",
        "creator_strategy_proposals",
        ["source_strategy_proposal_id"],
        ["id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    op.drop_constraint(
        "content_brief_source_strategy_proposal",
        "content_briefs",
        type_="foreignkey",
    )
    op.drop_column("content_briefs", "source_strategy_proposal_id")
