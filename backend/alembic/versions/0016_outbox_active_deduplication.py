"""Restrict outbox request deduplication to undispatched events.

Revision ID: 0016_outbox_active_deduplication
Revises: 0015_brief_source_proposal
Create Date: 2026-09-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016_outbox_active_deduplication"
down_revision: str | None = "0015_brief_source_proposal"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("outbox_event_deduplication", "outbox_events", type_="unique")
    op.create_index(
        "outbox_event_active_deduplication",
        "outbox_events",
        ["event_type", "deduplication_key"],
        unique=True,
        postgresql_where=sa.text("dispatched_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("outbox_event_active_deduplication", table_name="outbox_events")
    # Downgrade cannot preserve multiple historical dispatches under the prior permanent key.
    op.execute(
        """
        WITH ranked AS (
            SELECT id,
                   row_number() OVER (
                       PARTITION BY event_type, deduplication_key
                       ORDER BY
                           CASE WHEN dispatched_at IS NULL THEN 0 ELSE 1 END,
                           dispatched_at DESC NULLS LAST,
                           id DESC
                   ) AS row_number
            FROM outbox_events
        )
        DELETE FROM outbox_events AS event
        USING ranked
        WHERE event.id = ranked.id AND ranked.row_number > 1
        """
    )
    op.create_unique_constraint(
        "outbox_event_deduplication",
        "outbox_events",
        ["event_type", "deduplication_key"],
    )
