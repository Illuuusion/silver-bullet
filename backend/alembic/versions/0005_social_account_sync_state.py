"""Add durable provider-neutral social account synchronization state.

Revision ID: 0005_social_account_sync_state
Revises: 0004_runtime_vault_outbox
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0005_social_account_sync_state"
down_revision = "0004_runtime_vault_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "social_account_sync_states",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("social_account_id", sa.Uuid(), nullable=False),
        sa.Column("sync_kind", sa.String(length=64), nullable=False),
        sa.Column("last_successful_sync_at", sa.DateTime(timezone=True)),
        sa.Column("last_started_sync_at", sa.DateTime(timezone=True)),
        sa.Column("latest_known_provider_content_id", sa.String(length=255)),
        sa.Column("latest_known_published_at", sa.DateTime(timezone=True)),
        sa.Column("last_result", postgresql.JSONB()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["social_account_id"], ["social_accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "social_account_id", "sync_kind", name="social_account_sync_state_kind"
        ),
    )
    op.create_index(
        "ix_social_account_sync_states_account",
        "social_account_sync_states",
        ["social_account_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_social_account_sync_states_account", table_name="social_account_sync_states")
    op.drop_table("social_account_sync_states")
