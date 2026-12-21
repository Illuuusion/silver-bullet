"""Independent refresh leases and generation-scoped durable dispatch identity."""

import sqlalchemy as sa
from alembic import op

revision = "0051"
down_revision = "0050"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("social_connections", sa.Column("refresh_attempt_id", sa.Uuid()))
    for name in ("refresh_started_at", "refresh_failed_at"):
        op.add_column("social_connections", sa.Column(name, sa.DateTime(timezone=True)))
    op.create_index(
        "credential_refresh_outbox_identity",
        "outbox_events",
        ["event_type", "deduplication_key"],
        unique=True,
        postgresql_where=sa.text("event_type = 'social.credential_refresh.requested'"),
    )


def downgrade() -> None:
    op.drop_index("credential_refresh_outbox_identity", table_name="outbox_events")
    for name in ("refresh_failed_at", "refresh_started_at", "refresh_attempt_id"):
        op.drop_column("social_connections", name)
