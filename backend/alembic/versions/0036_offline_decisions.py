"""Persist immutable offline Decision V1 artifacts after Stage 12A head."""

import sqlalchemy as sa
from alembic import op

revision = "0036_offline_decisions"
down_revision = "0035_finalized_evidence_availability"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "decisions",
        sa.Column("decision_id", sa.Uuid(), primary_key=True),
        sa.Column("creator_id", sa.Uuid(), sa.ForeignKey("creators.id"), nullable=False),
        sa.Column(
            "social_account_id", sa.Uuid(), sa.ForeignKey("social_accounts.id"), nullable=False
        ),
        sa.Column("context_fingerprint", sa.String(64), nullable=False),
        sa.Column("decision_schema_version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(48), nullable=False),
        sa.Column("context_json", sa.Text(), nullable=False),
        sa.Column("model_context_json", sa.Text(), nullable=False),
        sa.Column("output_json", sa.Text(), nullable=False),
        sa.Column("producer_json", sa.Text(), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.CheckConstraint("decision_schema_version = 1", name="decision_v1_schema"),
        sa.CheckConstraint("attempt_count BETWEEN 1 AND 2", name="decision_attempt_count"),
        sa.CheckConstraint(
            "status IN ('generic_ideation', 'weak_evidence_experiment', "
            "'personalized_experiment', 'abstain')",
            name="decision_status",
        ),
    )
    op.create_index("ix_decisions_context_fingerprint", "decisions", ["context_fingerprint"])
    op.execute("""
        CREATE FUNCTION reject_decision_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'Decision is immutable'; END $$;
        CREATE TRIGGER decisions_immutable BEFORE UPDATE OR DELETE ON decisions
        FOR EACH ROW EXECUTE FUNCTION reject_decision_mutation();
    """)


def downgrade() -> None:
    connection = op.get_bind()
    if connection.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM decisions)")):
        raise RuntimeError("cannot downgrade populated immutable Decisions")
    op.drop_table("decisions")
    op.execute("DROP FUNCTION reject_decision_mutation()")
