"""Real User identity and session foundation; legacy creators remain unowned."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0038_identity_sessions"
down_revision: str | None = "0037_decision_outcomes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def timestamp(
    name: str, *, nullable: bool = False, default: bool = False
) -> sa.Column[sa.DateTime]:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=nullable,
        server_default=sa.text("CURRENT_TIMESTAMP") if default else None,
    )


def user_fk(*, nullable: bool = False) -> sa.Column[sa.UUID]:
    return sa.Column(
        "user_id", sa.UUID(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=nullable
    )


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("status", sa.String(32), nullable=False),
        timestamp("created_at", default=True),
        timestamp("updated_at", default=True),
        sa.CheckConstraint("status IN ('active', 'disabled')", name="user_status"),
    )
    op.create_table(
        "auth_identities",
        sa.Column("id", sa.UUID(), primary_key=True),
        user_fk(),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("issuer", sa.String(255), nullable=False),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("email_address", sa.String(254), nullable=True),
        timestamp("verified_at"),
        timestamp("created_at", default=True),
        sa.CheckConstraint("provider IN ('email')", name="identity_provider"),
        sa.UniqueConstraint("provider", "issuer", "subject", name="auth_identity_subject"),
    )
    op.create_index("ix_auth_identities_user_id", "auth_identities", ["user_id"])
    op.create_table(
        "user_sessions",
        sa.Column("id", sa.UUID(), primary_key=True),
        user_fk(),
        sa.Column("secret_digest", sa.String(64), nullable=False),
        sa.Column("csrf_secret_digest", sa.String(64), nullable=False),
        timestamp("created_at", default=True),
        timestamp("authenticated_at"),
        timestamp("expires_at"),
        timestamp("revoked_at", nullable=True),
        sa.UniqueConstraint("secret_digest", name="user_session_secret_digest"),
        sa.CheckConstraint("expires_at > authenticated_at", name="session_expiry"),
        sa.CheckConstraint("length(secret_digest) = 64", name="session_digest"),
        sa.CheckConstraint("length(csrf_secret_digest) = 64", name="session_csrf_digest"),
    )
    op.create_index("ix_user_sessions_user_id", "user_sessions", ["user_id"])
    op.create_table(
        "login_challenges",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("purpose", sa.String(32), nullable=False),
        sa.Column("subject", sa.String(254), nullable=False),
        sa.Column("secret_digest", sa.String(64), nullable=False),
        sa.Column("browser_binding_digest", sa.String(64), nullable=False),
        user_fk(nullable=True),
        timestamp("created_at", default=True),
        timestamp("expires_at"),
        timestamp("consumed_at", nullable=True),
        sa.CheckConstraint("purpose IN ('sign_in')", name="challenge_purpose"),
        sa.CheckConstraint("expires_at > created_at", name="challenge_expiry"),
        sa.CheckConstraint("length(secret_digest) = 64", name="challenge_digest"),
        sa.CheckConstraint("length(browser_binding_digest) = 64", name="challenge_binding_digest"),
        sa.UniqueConstraint("secret_digest", name="login_challenge_secret_digest"),
    )
    op.create_index("ix_login_challenges_user_id", "login_challenges", ["user_id"])
    op.create_index("ix_login_challenges_expires_at", "login_challenges", ["expires_at"])
    op.add_column("creators", sa.Column("owner_user_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        "fk_creators_owner_user_id_users",
        "creators",
        "users",
        ["owner_user_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint("uq_creators_owner_user_id", "creators", ["owner_user_id"])


def downgrade() -> None:
    # Match existing durable-foundation revisions: refuse lossy populated downgrade.
    connection = op.get_bind()
    if any(
        connection.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table})"))
        for table in ("users", "auth_identities", "user_sessions", "login_challenges")
    ):
        raise RuntimeError("cannot downgrade identity foundation while identity data exists")
    op.drop_constraint("uq_creators_owner_user_id", "creators", type_="unique")
    op.drop_constraint("fk_creators_owner_user_id_users", "creators", type_="foreignkey")
    op.drop_column("creators", "owner_user_id")
    for table in ("login_challenges", "user_sessions", "auth_identities", "users"):
        op.drop_table(table)
