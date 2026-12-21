"""Recoverable notes, job timing and metadata-only catalog checkpoints.

Revision ID: 0059
Revises: 0058
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("studio_notes", sa.Column("deleted_at", sa.DateTime(timezone=True)))
    op.add_column("studio_jobs", sa.Column("started_at", sa.DateTime(timezone=True)))
    op.add_column("studio_jobs", sa.Column("finished_at", sa.DateTime(timezone=True)))
    op.add_column("studio_jobs", sa.Column("timings", JSONB(), nullable=False, server_default="{}"))
    op.add_column(
        "recent_content_imports",
        sa.Column("catalog_only", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("recent_content_imports", sa.Column("retry_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    # Refuse to silently expose deleted notes or discard new operational state.
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM studio_notes WHERE deleted_at IS NOT NULL)
        OR EXISTS (SELECT 1 FROM recent_content_imports WHERE catalog_only OR retry_at IS NOT NULL)
        OR EXISTS (SELECT 1 FROM studio_jobs WHERE started_at IS NOT NULL
                   OR finished_at IS NOT NULL OR timings <> '{}'::jsonb)
        THEN RAISE EXCEPTION '0059 contains state; export/restore procedure required';
        END IF; END $$""")
    op.drop_column("recent_content_imports", "retry_at")
    op.drop_column("recent_content_imports", "catalog_only")
    for column in ("timings", "finished_at", "started_at"):
        op.drop_column("studio_jobs", column)
    op.drop_column("studio_notes", "deleted_at")
