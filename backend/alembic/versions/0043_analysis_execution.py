"""Add source-scoped worker observations without duplicating artifact truth."""

import sqlalchemy as sa
from alembic import op

revision = "0043_analysis_execution"
down_revision = "0042_recent_content_import"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analysis_executions",
        sa.Column("execution_key", sa.String(512), primary_key=True),
        sa.Column(
            "asset_id",
            sa.Uuid(),
            sa.ForeignKey("content_media_assets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source_revision", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.clock_timestamp(),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "state IN ('running', 'completed', 'failed')", name="analysis_execution_state"
        ),
        sa.CheckConstraint("source_revision > 0", name="analysis_execution_revision"),
    )
    op.create_index(
        "analysis_execution_source",
        "analysis_executions",
        ["asset_id", "source_revision", "stage", "started_at"],
    )

    op.create_index(
        "workspace_recent_account_content",
        "content_items",
        ["social_account_id", sa.text("published_at DESC NULLS LAST"), sa.text("id DESC")],
    )
    op.create_index(
        "workspace_media_intents",
        "outbox_events",
        ["aggregate_id", "event_type"],
        postgresql_where=sa.text("event_type LIKE 'media.%'"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM analysis_executions)")):
        raise RuntimeError("cannot discard execution observations")
    op.drop_index("workspace_recent_account_content", table_name="content_items")
    op.drop_index("workspace_media_intents", table_name="outbox_events")
    op.drop_table("analysis_executions")
