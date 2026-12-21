"""Draft-specific attributed creator input and editable production instructions; no backfill."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0054_reel_brief_context"
down_revision = "0053_draft_publication"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("content_briefs", sa.Column("creator_context", postgresql.JSONB(), nullable=True))
    op.add_column("content_briefs", sa.Column("production_plan", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.execute("""
    DO $$ BEGIN IF EXISTS (SELECT 1 FROM content_briefs
      WHERE creator_context IS NOT NULL OR production_plan IS NOT NULL)
      THEN RAISE EXCEPTION 'creator context and production plans must be retained';
    END IF; END $$;
    """)
    op.drop_column("content_briefs", "production_plan")
    op.drop_column("content_briefs", "creator_context")
