"""Independent creator goals and offline Reel recommendations.

Revision ID: 0055
Revises: 0054
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0055"
down_revision = "0054_reel_brief_context"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "creator_goal_versions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "creator_id",
            sa.Uuid(),
            sa.ForeignKey("creators.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("goals", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("creator_id", "version"),
        sa.CheckConstraint("version > 0", name="goal_version_positive"),
    )
    op.create_table(
        "reel_recommendations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "creator_id",
            sa.Uuid(),
            sa.ForeignKey("creators.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.Uuid(), nullable=False),
        sa.Column("command", postgresql.JSONB(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("creator_id", "idempotency_key"),
    )
    # Append-only history; deletion remains possible through owner deletion/retention.
    op.execute("""CREATE FUNCTION immutable_reel_history() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'reel history is immutable'; END $$""")
    for table in ("creator_goal_versions", "reel_recommendations"):
        op.execute(
            f"CREATE TRIGGER immutable_history BEFORE UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION immutable_reel_history()"
        )


def downgrade() -> None:
    # Hold both locks until Alembic's PostgreSQL transaction ends. A check without
    # locks would race an INSERT between the emptiness check and DROP TABLE.
    op.execute("LOCK TABLE creator_goal_versions, reel_recommendations IN ACCESS EXCLUSIVE MODE")
    op.execute("""
    DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM creator_goal_versions)
        OR EXISTS (SELECT 1 FROM reel_recommendations)
      THEN RAISE EXCEPTION 'cannot discard recommendation history; use forward recovery';
      END IF;
    END $$;
    """)
    op.drop_table("reel_recommendations")
    op.drop_table("creator_goal_versions")
    op.execute("DROP FUNCTION immutable_reel_history()")
