"""Add bounded first-import progress without changing canonical analytical tables."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0042_recent_content_import"
down_revision: str | None = "0041_connection_account_resource"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "recent_content_imports",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("creator_id", sa.Uuid(), sa.ForeignKey("creators.id"), nullable=False),
        sa.Column(
            "social_account_id", sa.Uuid(), sa.ForeignKey("social_accounts.id"), nullable=False
        ),
        sa.Column(
            "connection_id", sa.Uuid(), sa.ForeignKey("social_connections.id"), nullable=False
        ),
        sa.Column("authorization_generation", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("max_items", sa.Integer(), nullable=False),
        sa.Column("max_pages", sa.Integer(), nullable=False),
        sa.Column("page_size", sa.Integer(), nullable=False),
        sa.Column("discovered", sa.Integer(), nullable=False),
        sa.Column("imported", sa.Integer(), nullable=False),
        sa.Column("created", sa.Integer(), nullable=False),
        sa.Column("skipped", sa.Integer(), nullable=False),
        sa.Column("queued_for_analysis", sa.Integer(), nullable=False),
        sa.Column("pages", sa.Integer(), nullable=False),
        sa.Column("metrics_available", sa.Boolean(), nullable=False),
        sa.Column("error", sa.String(64)),
        sa.Column("seen_ids", JSONB(), nullable=False),
        sa.Column("cursor_hashes", JSONB(), nullable=False),
        sa.Column("next_cursor", sa.String(2048)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.clock_timestamp(),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "state IN ('importing', 'completed', 'partial', 'failed')", name="recent_import_state"
        ),
        sa.CheckConstraint(
            "max_items BETWEEN 1 AND 50 AND max_pages BETWEEN 1 AND 10 "
            "AND page_size BETWEEN 1 AND 20",
            name="recent_import_bounds",
        ),
        sa.CheckConstraint(
            "discovered >= 0 AND imported >= 0 AND created >= 0 AND skipped >= 0 "
            "AND queued_for_analysis >= 0 AND pages >= 0 "
            "AND imported <= max_items AND pages <= max_pages",
            name="recent_import_counts",
        ),
    )
    op.create_index(
        "recent_import_active_account",
        "recent_content_imports",
        ["social_account_id"],
        unique=True,
        postgresql_where=sa.text("state = 'importing'"),
    )
    op.create_index(
        "recent_import_account_created",
        "recent_content_imports",
        ["social_account_id", "created_at"],
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM recent_content_imports)")):
        raise RuntimeError("cannot discard durable import history")
    op.drop_table("recent_content_imports")
