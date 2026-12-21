"""Add resumable full catalog scans without changing bounded legacy imports.

Revision ID: 0060
Revises: 0059
"""

import sqlalchemy as sa
from alembic import op

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "recent_content_imports",
        sa.Column("full_history", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    for name in ("oldest_found_at", "checkpoint_at"):
        op.add_column("recent_content_imports", sa.Column(name, sa.DateTime(timezone=True)))
    op.add_column("recent_content_imports", sa.Column("coverage_error", sa.String(64)))
    op.drop_constraint("recent_import_state", "recent_content_imports", type_="check")
    op.create_check_constraint(
        "recent_import_state",
        "recent_content_imports",
        "state IN ('importing', 'completed', 'partial', 'failed', 'paused')",
    )
    op.drop_constraint("recent_import_counts", "recent_content_imports", type_="check")
    op.create_check_constraint(
        "recent_import_counts",
        "recent_content_imports",
        "discovered >= 0 AND imported >= 0 AND created >= 0 AND skipped >= 0 "
        "AND queued_for_analysis >= 0 AND pages >= 0 "
        "AND (full_history OR (imported <= max_items AND pages <= max_pages))",
    )
    op.create_check_constraint(
        "recent_import_full_catalog",
        "recent_content_imports",
        "NOT full_history OR catalog_only",
    )


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM recent_content_imports WHERE full_history OR state = 'paused'
            OR oldest_found_at IS NOT NULL OR checkpoint_at IS NOT NULL
            OR coverage_error IS NOT NULL)
        THEN RAISE EXCEPTION '0060 contains checkpoints; export/restore procedure required';
        END IF; END $$""")
    op.drop_constraint("recent_import_full_catalog", "recent_content_imports", type_="check")
    op.drop_constraint("recent_import_counts", "recent_content_imports", type_="check")
    op.create_check_constraint(
        "recent_import_counts",
        "recent_content_imports",
        "discovered >= 0 AND imported >= 0 AND created >= 0 AND skipped >= 0 "
        "AND queued_for_analysis >= 0 AND pages >= 0 "
        "AND imported <= max_items AND pages <= max_pages",
    )
    op.drop_constraint("recent_import_state", "recent_content_imports", type_="check")
    op.create_check_constraint(
        "recent_import_state",
        "recent_content_imports",
        "state IN ('importing', 'completed', 'partial', 'failed')",
    )
    for name in ("coverage_error", "checkpoint_at", "oldest_found_at", "full_history"):
        op.drop_column("recent_content_imports", name)
