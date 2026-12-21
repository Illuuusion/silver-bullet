"""Permit Instagram identities; preserve existing namespace uniqueness."""

from alembic import op
from sqlalchemy import text

revision = "0049_instagram_auth_identity"
down_revision = "0048_decision_refresh"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(
        op.f("ck_auth_identities_identity_provider"), "auth_identities", type_="check"
    )
    op.create_check_constraint(
        "identity_provider", "auth_identities", "provider IN ('email', 'instagram')"
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT EXISTS (SELECT 1 FROM auth_identities WHERE provider = 'instagram')")
    ):
        raise RuntimeError("Cannot discard Instagram identity history")
    op.drop_constraint(
        op.f("ck_auth_identities_identity_provider"), "auth_identities", type_="check"
    )
    op.create_check_constraint("identity_provider", "auth_identities", "provider IN ('email')")
