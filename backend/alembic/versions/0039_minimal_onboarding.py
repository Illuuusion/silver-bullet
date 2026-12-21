"""Add minimal onboarding to the existing Creator; no ownership backfill."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0039_minimal_onboarding"
down_revision: str | None = "0038_identity_sessions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "creators",
        sa.Column("preferred_language", sa.String(2), nullable=False, server_default="en"),
    )
    op.add_column("creators", sa.Column("onboarding_completed_at", sa.DateTime(timezone=True)))
    op.create_check_constraint(
        "creator_preferred_language", "creators", "preferred_language IN ('ru', 'en')"
    )
    op.create_index(
        "ix_login_challenges_subject_binding",
        "login_challenges",
        ["subject", "browser_binding_digest"],
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM creators WHERE onboarding_completed_at IS NOT NULL "
            "OR preferred_language <> 'en')"
        )
    ):
        raise RuntimeError("cannot downgrade while onboarding data exists")
    op.drop_index("ix_login_challenges_subject_binding", table_name="login_challenges")
    op.drop_constraint("creator_preferred_language", "creators", type_="check")
    op.drop_column("creators", "onboarding_completed_at")
    op.drop_column("creators", "preferred_language")
