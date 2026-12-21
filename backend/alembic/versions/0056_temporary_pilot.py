"""Temporary synthetic pilot admission and shared cooldown counters.

Revision ID: 0056
Revises: 0055
"""

import sqlalchemy as sa
from alembic import op

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pilot_access",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("handle", sa.String(64), unique=True, nullable=False),
        sa.Column("invite_digest", sa.String(64), unique=True, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("redeemed_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("credential_digest", sa.String(64)),
        sa.CheckConstraint("length(invite_digest) = 64", name="pilot_invite_digest"),
        sa.CheckConstraint(
            "credential_digest IS NULL OR length(credential_digest) = 64",
            name="pilot_credential_digest",
        ),
    )
    op.create_table(
        "pilot_rate_buckets",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("bucket_window", sa.BigInteger(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.CheckConstraint("count > 0", name="pilot_rate_count"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE pilot_access, pilot_rate_buckets IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM pilot_access)
        THEN RAISE EXCEPTION 'cannot discard pilot access; use forward recovery';
        END IF; END $$""")
    op.drop_table("pilot_rate_buckets")
    op.drop_table("pilot_access")
