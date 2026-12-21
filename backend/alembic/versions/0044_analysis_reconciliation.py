"""Bound stale execution reconciliation without adding product truth."""

import sqlalchemy as sa
from alembic import op

revision = "0044_analysis_reconciliation"
down_revision = "0043_analysis_execution"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("analysis_executions", sa.Column("checked_at", sa.DateTime(timezone=True)))
    op.create_index(
        "analysis_execution_reconciliation",
        "analysis_executions",
        [sa.text("coalesce(checked_at, started_at)")],
        postgresql_where=sa.text("state = 'running'"),
    )


def downgrade() -> None:
    op.drop_index("analysis_execution_reconciliation", table_name="analysis_executions")
    op.drop_column("analysis_executions", "checked_at")
