"""Typed safe failures and execution attempt generations, preserving old observations."""

import sqlalchemy as sa
from alembic import op

revision = "0047_analysis_retry"
down_revision = "0046_representation_transcript_selection"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "analysis_executions",
        sa.Column("generation", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("analysis_executions", sa.Column("failure_category", sa.String(16)))
    op.create_check_constraint(
        "analysis_execution_generation", "analysis_executions", "generation >= 0"
    )
    op.create_check_constraint(
        "analysis_execution_failure",
        "analysis_executions",
        "failure_category IS NULL OR failure_category IN "
        "('transient','timeout','canceled','terminated','invalid','security','stale','unknown')",
    )


def downgrade() -> None:
    connection = op.get_bind()
    if connection.scalar(
        sa.text(
            "SELECT EXISTS(SELECT 1 FROM analysis_executions "
            "WHERE generation > 0 OR failure_category IS NOT NULL)"
        )
    ):
        raise RuntimeError("Refusing to discard analysis recovery observations")
    op.drop_constraint("analysis_execution_failure", "analysis_executions", type_="check")
    op.drop_constraint("analysis_execution_generation", "analysis_executions", type_="check")
    op.drop_column("analysis_executions", "failure_category")
    op.drop_column("analysis_executions", "generation")
