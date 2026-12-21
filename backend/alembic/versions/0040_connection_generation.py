"""Fence browser authorization replacement without changing historical content."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0040_connection_generation"
down_revision: str | None = "0039_minimal_onboarding"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "social_connections",
        sa.Column("authorization_generation", sa.Integer(), nullable=False, server_default="1"),
    )
    op.create_check_constraint(
        "connection_generation", "social_connections", "authorization_generation >= 1"
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM social_connections WHERE authorization_generation > 1)"
        )
    ):
        raise RuntimeError("cannot discard authorization fencing history")
    op.drop_constraint("connection_generation", "social_connections", type_="check")
    op.drop_column("social_connections", "authorization_generation")
