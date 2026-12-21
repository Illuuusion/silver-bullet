"""Separate namespaced provider principals from explicitly linked account resources.

Legacy rows retain NULL namespace/link: no undocumented identifier backfill.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0041_connection_account_resource"
down_revision: str | None = "0040_connection_generation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("social_connections", sa.Column("provider_issuer", sa.String(255)))
    op.add_column("social_connections", sa.Column("social_account_id", sa.Uuid()))
    op.create_unique_constraint(
        "social_account_owner_platform", "social_accounts", ["id", "creator_id", "platform"]
    )
    op.create_foreign_key(
        "connection_owned_account",
        "social_connections",
        "social_accounts",
        ["social_account_id", "creator_id", "provider"],
        ["id", "creator_id", "platform"],
    )
    op.create_unique_constraint("connection_account", "social_connections", ["social_account_id"])
    op.drop_index("uq_social_connections_provider_subject", table_name="social_connections")
    op.create_index(
        "uq_social_connections_provider_subject",
        "social_connections",
        ["provider", "provider_issuer", "provider_subject_id"],
        unique=True,
        postgresql_where=sa.text("provider_subject_id IS NOT NULL AND provider_issuer IS NOT NULL"),
    )
    op.create_index(
        "uq_social_connections_legacy_subject",
        "social_connections",
        ["provider", "provider_subject_id"],
        unique=True,
        postgresql_where=sa.text("provider_subject_id IS NOT NULL AND provider_issuer IS NULL"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM social_connections "
            "WHERE provider_issuer IS NOT NULL OR social_account_id IS NOT NULL)"
        )
    ):
        raise RuntimeError("cannot discard namespaced principals or explicit account relationships")
    op.drop_index("uq_social_connections_legacy_subject", table_name="social_connections")
    op.drop_index("uq_social_connections_provider_subject", table_name="social_connections")
    op.create_index(
        "uq_social_connections_provider_subject",
        "social_connections",
        ["provider", "provider_subject_id"],
        unique=True,
        postgresql_where=sa.text("provider_subject_id IS NOT NULL"),
    )
    op.drop_constraint("connection_account", "social_connections", type_="unique")
    op.drop_constraint("connection_owned_account", "social_connections", type_="foreignkey")
    op.drop_constraint("social_account_owner_platform", "social_accounts", type_="unique")
    op.drop_column("social_connections", "social_account_id")
    op.drop_column("social_connections", "provider_issuer")
