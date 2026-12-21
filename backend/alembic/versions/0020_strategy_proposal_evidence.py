"""Add immutable safe evidence snapshots to strategy proposals.

Revision ID: 0020_strategy_proposal_evidence
Revises: 0019_content_visual_observation
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0020_strategy_proposal_evidence"
down_revision = "0019_content_visual_observation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "creator_strategy_proposals",
        sa.Column("evidence", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("creator_strategy_proposals", "evidence")
