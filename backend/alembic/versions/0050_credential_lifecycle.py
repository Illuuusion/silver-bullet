"""Credential lifecycle metadata on the existing authorization relationship."""

import sqlalchemy as sa
from alembic import op

revision = "0050"
down_revision = "0049_instagram_auth_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("social_connections", sa.Column("credential_kind", sa.String(32)))
    op.add_column(
        "social_connections", sa.Column("credential_issued_at", sa.DateTime(timezone=True))
    )
    op.add_column("social_connections", sa.Column("credential_upgrade_state", sa.String(32)))
    op.add_column("social_connections", sa.Column("upgrade_attempt_id", sa.Uuid()))
    op.add_column("social_connections", sa.Column("upgrade_started_at", sa.DateTime(timezone=True)))
    # Existing login PENDING rows are explicitly incomplete, never activated by migration.
    op.execute(
        "UPDATE social_connections SET credential_kind = 'short_lived', "
        "credential_upgrade_state = 'requires_credential_upgrade' "
        "WHERE status = 'pending' AND access_token_secret_ref IS NOT NULL"
    )
    op.create_check_constraint(
        "connection_credential_kind",
        "social_connections",
        "credential_kind IS NULL OR credential_kind IN ('short_lived', 'long_lived')",
    )
    op.create_check_constraint(
        "connection_upgrade_state",
        "social_connections",
        "credential_upgrade_state IS NULL OR credential_upgrade_state IN "
        "('requires_credential_upgrade', 'upgrading', 'upgrade_retry', 'reconnect_required')",
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM social_connections "
            "WHERE credential_kind = 'long_lived' OR upgrade_attempt_id IS NOT NULL)"
        )
    ):
        raise RuntimeError("cannot discard credential lifecycle history")
    op.drop_constraint(
        op.f("ck_social_connections_connection_upgrade_state"), "social_connections", type_="check"
    )
    op.drop_constraint(
        op.f("ck_social_connections_connection_credential_kind"),
        "social_connections",
        type_="check",
    )
    for name in (
        "upgrade_started_at",
        "upgrade_attempt_id",
        "credential_upgrade_state",
        "credential_issued_at",
        "credential_kind",
    ):
        op.drop_column("social_connections", name)
