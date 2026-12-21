"""Persist creator-authored content brief outcome learnings."""

import sqlalchemy as sa
from alembic import op

revision = "0012_brief_outcome_learning"
down_revision = "0011_brief_outcome_snapshot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_brief_outcome_learnings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("creator_id", sa.Uuid(), nullable=False),
        sa.Column("content_brief_id", sa.Uuid(), nullable=False),
        sa.Column("outcome_snapshot_id", sa.Uuid(), nullable=False),
        sa.Column("what_worked", sa.String(length=1000), nullable=False),
        sa.Column("what_to_change", sa.String(length=1000), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["creator_id"], ["creators.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["content_brief_id"], ["content_briefs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["outcome_snapshot_id"],
            ["content_brief_outcome_snapshots.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "content_brief_outcome_learning_brief_created",
        "content_brief_outcome_learnings",
        ["content_brief_id", "created_at", "id"],
    )


def downgrade() -> None:
    op.drop_index(
        "content_brief_outcome_learning_brief_created",
        "content_brief_outcome_learnings",
    )
    op.drop_table("content_brief_outcome_learnings")
