"""Add canonical social connection persistence.

Revision ID: 0002_social_connections
Revises: 0001_canonical_social_content
Create Date: 2026-09-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_social_connections"
down_revision: str | None = "0001_canonical_social_content"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "social_connections",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("creator_id", sa.UUID(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("provider_subject_id", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("granted_scopes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("access_token_secret_ref", sa.String(length=255), nullable=True),
        sa.Column("refresh_token_secret_ref", sa.String(length=255), nullable=True),
        sa.Column("access_token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refresh_token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("connected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("disconnected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_refresh_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint("provider IN ('instagram')", name="social_connection_provider"),
        sa.CheckConstraint(
            "status IN ('pending', 'active', 'expired', 'revoked', 'disconnected', 'error')",
            name="social_connection_status",
        ),
        sa.ForeignKeyConstraint(
            ["creator_id"],
            ["creators.id"],
            ondelete="CASCADE",
            name="fk_social_connections_creator_id_creators",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_social_connections"),
    )
    op.create_index(
        "ix_social_connections_creator_provider", "social_connections", ["creator_id", "provider"]
    )
    op.create_index(
        "uq_social_connections_provider_subject",
        "social_connections",
        ["provider", "provider_subject_id"],
        unique=True,
        postgresql_where=sa.text("provider_subject_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_social_connections_provider_subject", table_name="social_connections")
    op.drop_index("ix_social_connections_creator_provider", table_name="social_connections")
    op.drop_table("social_connections")
