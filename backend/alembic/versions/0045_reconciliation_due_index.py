"""Index the complete reconciliation eligibility time and deterministic tie-breaker."""

import sqlalchemy as sa
from alembic import op

revision = "0045_reconciliation_due_index"
down_revision = "0044_analysis_reconciliation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "analysis_execution_reconciliation_due",
        "analysis_executions",
        [
            sa.text(
                "greatest(timezone('UTC', started_at) + interval '2 minutes', "
                "timezone('UTC', coalesce(checked_at, started_at)) + interval '1 minute')"
            ),
            "execution_key",
        ],
        postgresql_where=sa.text("state = 'running'"),
    )
    op.drop_index("analysis_execution_reconciliation", table_name="analysis_executions")


def downgrade() -> None:
    op.create_index(
        "analysis_execution_reconciliation",
        "analysis_executions",
        [sa.text("coalesce(checked_at, started_at)")],
        postgresql_where=sa.text("state = 'running'"),
    )
    op.drop_index("analysis_execution_reconciliation_due", table_name="analysis_executions")
