"""Frozen, exact-source comparable performance evidence."""

import sqlalchemy as sa
from alembic import op

revision = "0032_comparable_performance_evidence"
down_revision = "0031_content_semantic_annotations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "comparable_performance_evidence",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("population_fingerprint", sa.String(64), nullable=False),
        sa.Column(
            "target_content_item_id", sa.Uuid(), sa.ForeignKey("content_items.id"), nullable=False
        ),
        sa.Column("creator_id", sa.Uuid(), sa.ForeignKey("creators.id"), nullable=False),
        sa.Column(
            "social_account_id", sa.Uuid(), sa.ForeignKey("social_accounts.id"), nullable=False
        ),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("content_kind", sa.String(32), nullable=False),
        sa.Column("representation_id", sa.Uuid(), sa.ForeignKey("content_representations.id")),
        sa.Column("metric_name", sa.String(64), nullable=False),
        sa.Column("metric_unit", sa.String(16), nullable=False),
        sa.Column("horizon", sa.String(16), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("horizon_policy_version", sa.Integer(), nullable=False),
        sa.Column("comparison_policy_version", sa.Integer(), nullable=False),
        sa.Column("metric_formula_version", sa.Integer(), nullable=False),
        sa.Column("target_published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("target_observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("target_age_seconds", sa.Numeric(20, 6), nullable=False),
        sa.Column(
            "target_snapshot_id", sa.Uuid(), sa.ForeignKey("metric_snapshots.id"), nullable=False
        ),
        sa.Column(
            "target_denominator_snapshot_id", sa.Uuid(), sa.ForeignKey("metric_snapshots.id")
        ),
        sa.Column("target_value", sa.Numeric(30, 12), nullable=False),
        sa.Column("member_count", sa.Integer(), nullable=False),
        sa.Column("median_value", sa.Numeric(30, 12), nullable=False),
        sa.Column("percentile_rank", sa.Numeric(20, 12), nullable=False),
        sa.Column("difference_from_median", sa.Numeric(30, 12), nullable=False),
        sa.Column("ratio_to_median", sa.Numeric(30, 12)),
        sa.Column("is_frozen", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("fingerprint", name="comparable_performance_evidence_fingerprint"),
        sa.CheckConstraint(
            "schema_version = 1 AND horizon_policy_version = 1 AND "
            "comparison_policy_version = 1 AND metric_formula_version = 1",
            name="comparable_performance_versions",
        ),
        sa.CheckConstraint("member_count >= 5", name="comparable_performance_minimum"),
        sa.CheckConstraint(
            "target_value >= 0 AND median_value >= 0", name="comparable_performance_values"
        ),
        sa.CheckConstraint(
            "percentile_rank >= 0 AND percentile_rank <= 1",
            name="comparable_performance_percentile",
        ),
        sa.CheckConstraint("target_age_seconds >= 0", name="comparable_performance_target_age"),
    )
    op.create_index(
        "ix_comparable_performance_target",
        "comparable_performance_evidence",
        ["target_content_item_id", "horizon", "metric_name"],
    )
    op.create_table(
        "comparable_performance_evidence_members",
        sa.Column(
            "evidence_id",
            sa.Uuid(),
            sa.ForeignKey("comparable_performance_evidence.id"),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("content_item_id", sa.Uuid(), sa.ForeignKey("content_items.id"), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("age_seconds", sa.Numeric(20, 6), nullable=False),
        sa.Column("snapshot_id", sa.Uuid(), sa.ForeignKey("metric_snapshots.id"), nullable=False),
        sa.Column("denominator_snapshot_id", sa.Uuid(), sa.ForeignKey("metric_snapshots.id")),
        sa.Column("metric_value", sa.Numeric(30, 12), nullable=False),
        sa.UniqueConstraint(
            "evidence_id", "content_item_id", name="comparable_performance_member_content"
        ),
        sa.CheckConstraint("ordinal >= 0", name="comparable_performance_member_ordinal"),
        sa.CheckConstraint(
            "metric_value >= 0 AND age_seconds >= 0", name="comparable_performance_member_values"
        ),
    )
    op.execute("""
        CREATE FUNCTION enforce_comparable_performance_lifecycle() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            IF TG_OP = 'INSERT' AND NOT NEW.is_frozen THEN RETURN NEW; END IF;
            IF TG_OP = 'UPDATE' AND NOT OLD.is_frozen AND NEW.is_frozen
               AND (to_jsonb(NEW) - 'is_frozen') = (to_jsonb(OLD) - 'is_frozen')
               AND (SELECT count(*) FROM comparable_performance_evidence_members
                    WHERE evidence_id = OLD.id) = NEW.member_count THEN RETURN NEW; END IF;
            RAISE EXCEPTION 'comparable performance evidence is immutable';
        END $$
    """)
    op.execute(
        "CREATE TRIGGER comparable_performance_immutable BEFORE INSERT OR UPDATE OR DELETE "
        "ON comparable_performance_evidence FOR EACH ROW "
        "EXECUTE FUNCTION enforce_comparable_performance_lifecycle()"
    )
    op.execute("""
        CREATE FUNCTION enforce_comparable_performance_membership() RETURNS trigger
        LANGUAGE plpgsql AS $$ DECLARE frozen boolean; BEGIN
            IF TG_OP = 'INSERT' THEN
                SELECT is_frozen INTO frozen FROM comparable_performance_evidence
                WHERE id = NEW.evidence_id FOR UPDATE;
                IF frozen IS FALSE THEN RETURN NEW; END IF;
            END IF;
            RAISE EXCEPTION 'comparable performance membership is immutable';
        END $$
    """)
    op.execute(
        "CREATE TRIGGER comparable_performance_members_immutable "
        "BEFORE INSERT OR UPDATE OR DELETE ON comparable_performance_evidence_members "
        "FOR EACH ROW EXECUTE FUNCTION enforce_comparable_performance_membership()"
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM comparable_performance_evidence)")
    ):
        raise RuntimeError("cannot downgrade while comparable performance evidence exists")
    op.drop_table("comparable_performance_evidence_members")
    op.drop_index("ix_comparable_performance_target")
    op.drop_table("comparable_performance_evidence")
    op.execute("DROP FUNCTION enforce_comparable_performance_membership()")
    op.execute("DROP FUNCTION enforce_comparable_performance_lifecycle()")
