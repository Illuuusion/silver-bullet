"""Automatic refresh lineage and coalesced canonical-fact handoff."""

import sqlalchemy as sa
from alembic import op

revision = "0048_decision_refresh"
down_revision = "0047_analysis_retry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "decision_refreshes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "creator_id",
            sa.Uuid(),
            sa.ForeignKey("creators.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "account_id",
            sa.Uuid(),
            sa.ForeignKey("social_accounts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("input_fingerprint", sa.String(64), nullable=False),
        sa.Column("context_json", sa.Text()),
        sa.Column("producer_json", sa.Text()),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("decision_id", sa.Uuid(), sa.ForeignKey("decisions.decision_id")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint(
            "account_id", "input_fingerprint", name="decision_refresh_input_identity"
        ),
        sa.CheckConstraint(
            "status IN ('QUEUED','COMPLETED','ABSTAINED','FAILED_PERMANENT')",
            name="decision_refresh_status",
        ),
        sa.CheckConstraint(
            "(decision_id IS NULL) = (status IN ('QUEUED','FAILED_PERMANENT'))",
            name="decision_refresh_result",
        ),
        sa.CheckConstraint(
            "(context_json IS NULL) = (producer_json IS NULL)", name="decision_refresh_context"
        ),
    )
    op.create_index("decision_refresh_decision", "decision_refreshes", ["decision_id"], unique=True)
    op.create_index(
        "decision_refresh_outbox_identity",
        "outbox_events",
        ["event_type", "deduplication_key"],
        unique=True,
        postgresql_where=sa.text("event_type = 'decision.refresh.requested'"),
    )
    op.create_index(
        "decision_refresh_metric_window",
        "metric_snapshots",
        ["content_item_id", "metric_name", "observed_at", "id"],
    )
    op.create_index(
        "decision_refresh_representation_current",
        "content_representations",
        ["media_asset_id", "source_sha256", sa.text("available_at DESC"), "id"],
    )
    op.execute("""
    CREATE FUNCTION protect_decision_refresh_lineage() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF OLD.context_json IS NOT NULL AND
         (NEW.context_json IS DISTINCT FROM OLD.context_json
          OR NEW.producer_json IS DISTINCT FROM OLD.producer_json)
         OR OLD.decision_id IS NOT NULL AND NEW IS DISTINCT FROM OLD
         OR NEW.id <> OLD.id OR NEW.account_id <> OLD.account_id
         OR NEW.creator_id <> OLD.creator_id OR NEW.input_fingerprint <> OLD.input_fingerprint THEN
        RAISE EXCEPTION 'automatic Decision lineage is immutable';
      END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER decision_refresh_lineage BEFORE UPDATE ON decision_refreshes
      FOR EACH ROW EXECUTE FUNCTION protect_decision_refresh_lineage();
    """)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM decision_refreshes)")):
        raise RuntimeError("Refusing to discard automatic Decision lineage")
    op.drop_table("decision_refreshes")
    op.execute("DROP FUNCTION protect_decision_refresh_lineage()")
    op.drop_index("decision_refresh_outbox_identity", table_name="outbox_events")
    op.drop_index("decision_refresh_metric_window", table_name="metric_snapshots")
    op.drop_index("decision_refresh_representation_current", table_name="content_representations")
