"""Add normalized social account type metadata.

Revision ID: 0003_social_account_type
Revises: 0002_social_connections
Create Date: 2026-09-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_social_account_type"
down_revision: str | None = "0002_social_connections"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("social_accounts", sa.Column("account_type", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("social_accounts", "account_type")
