"""Append-only Decision disposition, experiment lineage, and outcome evaluations."""

import sqlalchemy as sa
from alembic import op

revision = "0037_decision_outcomes"
down_revision = "0036_offline_decisions"
branch_labels = None
depends_on = None


def _clock() -> sa.Column:
    return sa.Column(
        "available_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.text("clock_timestamp()"),
    )


def upgrade() -> None:
    op.create_table(
        "decision_dispositions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "decision_id",
            sa.Uuid(),
            sa.ForeignKey("decisions.decision_id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column("creator_id", sa.Uuid(), sa.ForeignKey("creators.id"), nullable=False),
        sa.Column(
            "social_account_id", sa.Uuid(), sa.ForeignKey("social_accounts.id"), nullable=False
        ),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("decision_status", sa.String(48), nullable=False),
        sa.Column("reason", sa.String(500)),
        _clock(),
        sa.CheckConstraint("status IN ('accepted','rejected')", name="decision_disposition_status"),
    )
    op.create_table(
        "decision_executions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "decision_id",
            sa.Uuid(),
            sa.ForeignKey("decisions.decision_id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "disposition_id",
            sa.Uuid(),
            sa.ForeignKey("decision_dispositions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("creator_id", sa.Uuid(), sa.ForeignKey("creators.id"), nullable=False),
        sa.Column(
            "social_account_id", sa.Uuid(), sa.ForeignKey("social_accounts.id"), nullable=False
        ),
        sa.Column("variable", sa.String(32), nullable=False),
        sa.Column("control_condition", sa.String(16), nullable=False),
        sa.Column("treatment_condition", sa.String(16), nullable=False),
        sa.Column("metric", sa.String(16), nullable=False),
        sa.Column("horizon", sa.String(8), nullable=False),
        sa.Column("trial_count", sa.Integer(), nullable=False),
        sa.Column("plan_policy", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False, unique=True),
        sa.Column("protocol_status", sa.String(16), nullable=False, server_default="on_protocol"),
        _clock(),
        sa.CheckConstraint("trial_count BETWEEN 2 AND 10", name="decision_execution_trial_count"),
        sa.CheckConstraint(
            "protocol_status IN ('on_protocol','deviated','abandoned')",
            name="decision_execution_protocol",
        ),
    )
    op.create_table(
        "decision_execution_trials",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "execution_id",
            sa.Uuid(),
            sa.ForeignKey("decision_executions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("trial_number", sa.Integer(), nullable=False),
        sa.Column("condition", sa.String(16), nullable=False),
        sa.Column("presence", sa.String(16), nullable=False),
        sa.UniqueConstraint("execution_id", "trial_number"),
        sa.CheckConstraint("trial_number BETWEEN 1 AND 10", name="decision_trial_number"),
        sa.CheckConstraint("condition IN ('control','treatment')", name="decision_trial_condition"),
        sa.CheckConstraint("presence IN ('absent','present')", name="decision_trial_presence"),
    )
    op.create_table(
        "decision_trial_publications",
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("decision_execution_trials.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column(
            "content_item_id",
            sa.Uuid(),
            sa.ForeignKey("content_items.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "content_brief_id",
            sa.Uuid(),
            sa.ForeignKey("content_briefs.id", ondelete="RESTRICT"),
            unique=True,
        ),
        _clock(),
    )
    op.create_table(
        "decision_execution_deviations",
        sa.Column(
            "execution_id",
            sa.Uuid(),
            sa.ForeignKey("decision_executions.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        _clock(),
        sa.CheckConstraint("status IN ('deviated','abandoned')", name="decision_deviation_status"),
    )
    op.create_table(
        "decision_outcome_evaluations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "decision_id",
            sa.Uuid(),
            sa.ForeignKey("decisions.decision_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "execution_id",
            sa.Uuid(),
            sa.ForeignKey("decision_executions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("evaluation_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False, unique=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        _clock(),
        sa.CheckConstraint(
            "status IN ('pending_publication','pending_maturity','missing_observation',"
            "'partially_evaluated','not_evaluable','evaluated')",
            name="decision_evaluation_status",
        ),
    )
    op.create_table(
        "decision_evaluation_sources",
        sa.Column(
            "evaluation_id",
            sa.Uuid(),
            sa.ForeignKey(
                "decision_outcome_evaluations.id",
                ondelete="RESTRICT",
                deferrable=True,
                initially="DEFERRED",
            ),
            nullable=False,
        ),
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("decision_execution_trials.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "snapshot_id",
            sa.Uuid(),
            sa.ForeignKey("metric_snapshots.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("evaluation_id", "trial_id"),
    )
    op.execute("""
        CREATE FUNCTION guard_decision_evaluation_source_insert() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            -- Parent and source inserts serialize on the evaluation identity.
            -- Sources may precede their deferred-FK parent in the same transaction.
            PERFORM pg_advisory_xact_lock(hashtextextended(NEW.evaluation_id::text, 13));
            IF EXISTS (
                SELECT 1 FROM decision_outcome_evaluations
                WHERE id = NEW.evaluation_id AND available_at IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Decision evaluation sources are sealed';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER decision_evaluation_sources_insert_guard
        BEFORE INSERT ON decision_evaluation_sources
        FOR EACH ROW EXECUTE FUNCTION guard_decision_evaluation_source_insert();
    """)
    op.execute("""
        CREATE FUNCTION verify_decision_evaluation_sources() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE stored_sources jsonb;
        DECLARE payload_sources jsonb;
        BEGIN
            PERFORM pg_advisory_xact_lock(hashtextextended(NEW.id::text, 13));
            SELECT COALESCE(
                jsonb_agg(
                    jsonb_build_array(trial_id::text, snapshot_id::text, published_at::text)
                    ORDER BY trial_id
                ), '[]'::jsonb
            ) INTO stored_sources
            FROM decision_evaluation_sources WHERE evaluation_id = NEW.id;
            SELECT COALESCE(
                jsonb_agg(
                    jsonb_build_array(
                        member->>'trial_id', member->>'snapshot_id',
                        (member->>'published_at')::timestamptz::text
                    ) ORDER BY member->>'trial_id'
                ), '[]'::jsonb
            ) INTO payload_sources
            FROM jsonb_array_elements(NEW.payload_json::jsonb->'trial_outcomes')
                 AS members(member);
            IF stored_sources IS DISTINCT FROM payload_sources THEN
                RAISE EXCEPTION 'Decision evaluation sources differ from payload';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER decision_outcome_evaluations_source_guard
        BEFORE INSERT ON decision_outcome_evaluations
        FOR EACH ROW EXECUTE FUNCTION verify_decision_evaluation_sources();
    """)
    op.execute("""
        CREATE FUNCTION reject_decision_outcome_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'Decision outcome lineage is immutable'; END $$;
    """)
    for table in (
        "decision_dispositions",
        "decision_executions",
        "decision_execution_trials",
        "decision_trial_publications",
        "decision_execution_deviations",
        "decision_outcome_evaluations",
        "decision_evaluation_sources",
    ):
        op.execute(
            f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION reject_decision_outcome_mutation()"
        )


def downgrade() -> None:
    connection = op.get_bind()
    for table in (
        "decision_dispositions",
        "decision_executions",
        "decision_execution_trials",
        "decision_trial_publications",
        "decision_execution_deviations",
        "decision_outcome_evaluations",
        "decision_evaluation_sources",
    ):
        if connection.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table})")):
            raise RuntimeError("cannot downgrade populated Decision outcome lineage")
    for table in (
        "decision_evaluation_sources",
        "decision_outcome_evaluations",
        "decision_execution_deviations",
        "decision_trial_publications",
        "decision_execution_trials",
        "decision_executions",
        "decision_dispositions",
    ):
        op.drop_table(table)
    op.execute("DROP FUNCTION verify_decision_evaluation_sources()")
    op.execute("DROP FUNCTION guard_decision_evaluation_source_insert()")
    op.execute("DROP FUNCTION reject_decision_outcome_mutation()")
