"""Separate public trends cache, global quota ledger and dedicated collection intents.

Revision ID: 0063
Revises: 0062
"""

from alembic import op

revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE trend_items (
        platform varchar(16) NOT NULL CHECK (platform IN ('youtube','instagram')),
        source_id varchar(128) NOT NULL, payload jsonb NOT NULL,
        fetched_at timestamptz NOT NULL, expires_at timestamptz NOT NULL,
        PRIMARY KEY(platform, source_id),
        CHECK (expires_at > fetched_at AND expires_at <= fetched_at + interval '30 days')
    )""")
    op.execute("CREATE INDEX trend_items_expiry ON trend_items(expires_at)")
    op.execute("""CREATE TABLE trend_tombstones (
        source_id varchar(128) PRIMARY KEY, observed_at timestamptz NOT NULL,
        expires_at timestamptz NOT NULL
    )""")
    op.execute("""CREATE TABLE trend_requests (
        key varchar(64) PRIMARY KEY, expires_at timestamptz NOT NULL,
        response jsonb, CHECK (length(key)=64)
    )""")
    op.execute("CREATE INDEX trend_requests_expiry ON trend_requests(expires_at)")
    op.execute("""CREATE TABLE trend_quota (
        day date NOT NULL, bucket varchar(16) NOT NULL CHECK (bucket IN ('search','details')),
        used integer NOT NULL CHECK (used >= 0), PRIMARY KEY(day,bucket)
    )""")
    op.execute("""CREATE TABLE trend_provider_state (
        provider varchar(32) PRIMARY KEY, status varchar(32) NOT NULL,
        last_success_at timestamptz, retry_at timestamptz
    )""")
    op.execute("""CREATE TABLE trend_collection_intents (
        id varchar(80) PRIMARY KEY, payload jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        dispatched boolean NOT NULL DEFAULT false
    )""")


def downgrade() -> None:
    for table in (
        "trend_collection_intents",
        "trend_provider_state",
        "trend_quota",
        "trend_requests",
        "trend_tombstones",
        "trend_items",
    ):
        op.execute(f"DROP TABLE {table}")
