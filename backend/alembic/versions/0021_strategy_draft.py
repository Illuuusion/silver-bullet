"""Add immutable strategy drafts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0021_strategy_draft"
down_revision = "0020_strategy_proposal_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "strategy_drafts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "creator_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("creators.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "strategy_proposal_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("creator_strategy_proposals.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("model_provider", sa.String(64), nullable=False),
        sa.Column("model_name", sa.String(256), nullable=False),
        sa.Column("prompt_version", sa.String(64), nullable=False),
        sa.Column("output_schema_version", sa.String(32), nullable=False),
        sa.Column("output", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("strategy_proposal_id", "version", name="strategy_draft_version"),
    )
    op.create_index(
        "strategy_draft_creator_proposal_version",
        "strategy_drafts",
        ["creator_id", "strategy_proposal_id", "version"],
    )


def downgrade() -> None:
    op.drop_index("strategy_draft_creator_proposal_version", table_name="strategy_drafts")
    op.drop_table("strategy_drafts")
