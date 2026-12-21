"""Allow content briefs to reference an owned outcome learning.

Revision ID: 0013_brief_source_learning
Revises: 0012_brief_outcome_learning
"""

import sqlalchemy as sa
from alembic import op

revision = "0013_brief_source_learning"
down_revision = "0012_brief_outcome_learning"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "content_briefs",
        sa.Column("source_outcome_learning_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "content_brief_source_outcome_learning",
        "content_briefs",
        "content_brief_outcome_learnings",
        ["source_outcome_learning_id"],
        ["id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    op.drop_constraint(
        "content_brief_source_outcome_learning",
        "content_briefs",
        type_="foreignkey",
    )
    op.drop_column("content_briefs", "source_outcome_learning_id")
