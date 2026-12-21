"""Frozen creator-scoped descriptive semantic/performance associations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0033_content_performance_associations"
down_revision = "0032_comparable_performance_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_performance_associations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("cohort_fingerprint", sa.String(64), nullable=False),
        sa.Column("creator_id", sa.Uuid(), sa.ForeignKey("creators.id"), nullable=False),
        sa.Column(
            "social_account_id", sa.Uuid(), sa.ForeignKey("social_accounts.id"), nullable=False
        ),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("content_kind", sa.String(32), nullable=False),
        sa.Column("feature", sa.String(32), nullable=False),
        sa.Column("metric_name", sa.String(64), nullable=False),
        sa.Column("metric_unit", sa.String(16), nullable=False),
        sa.Column("horizon", sa.String(16), nullable=False),
        sa.Column("performance_signal", sa.String(40), nullable=False),
        sa.Column("analysis_cutoff_published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("association_policy_version", sa.Integer(), nullable=False),
        sa.Column("definition", JSONB(), nullable=False),
        sa.Column("summary", JSONB(), nullable=False),
        sa.Column("candidate_count", sa.Integer(), nullable=False),
        sa.Column("eligible_count", sa.Integer(), nullable=False),
        sa.Column("excluded_missing_feature", sa.Integer(), nullable=False),
        sa.Column("excluded_missing_performance", sa.Integer(), nullable=False),
        sa.Column("sparse_group_count", sa.Integer(), nullable=False),
        sa.Column("member_count", sa.Integer(), nullable=False),
        sa.Column("is_frozen", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("fingerprint", name="content_performance_association_fingerprint"),
        sa.CheckConstraint(
            "schema_version = 1 AND association_policy_version = 1",
            name="content_performance_association_versions",
        ),
        sa.CheckConstraint(
            "candidate_count >= eligible_count AND eligible_count >= 10",
            name="content_performance_association_counts",
        ),
        sa.CheckConstraint(
            "member_count = eligible_count", name="content_performance_association_members"
        ),
        sa.CheckConstraint(
            "excluded_missing_feature >= 0 AND excluded_missing_performance >= 0 "
            "AND candidate_count = eligible_count + excluded_missing_feature + "
            "excluded_missing_performance",
            name="content_performance_association_accounting",
        ),
        sa.CheckConstraint(
            "sparse_group_count >= 0 AND sparse_group_count <= eligible_count",
            name="content_performance_association_sparse",
        ),
    )
    op.create_index(
        "ix_content_performance_association_scope",
        "content_performance_associations",
        ["social_account_id", "feature", "metric_name", "horizon", "analysis_cutoff_published_at"],
    )
    op.create_table(
        "content_performance_association_members",
        sa.Column(
            "association_id",
            sa.Uuid(),
            sa.ForeignKey("content_performance_associations.id"),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column(
            "representation_id",
            sa.Uuid(),
            sa.ForeignKey("content_representations.id"),
            nullable=False,
        ),
        sa.Column(
            "annotation_id",
            sa.Uuid(),
            sa.ForeignKey("content_semantic_annotations.id"),
            nullable=False,
        ),
        sa.Column(
            "performance_evidence_id",
            sa.Uuid(),
            sa.ForeignKey("comparable_performance_evidence.id"),
            nullable=False,
        ),
        sa.Column("content_item_id", sa.Uuid(), sa.ForeignKey("content_items.id"), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("feature_value", sa.String(120), nullable=False),
        sa.Column("performance_value", sa.Numeric(30, 12), nullable=False),
        sa.UniqueConstraint(
            "association_id",
            "content_item_id",
            name="content_performance_association_member_content",
        ),
        sa.CheckConstraint("ordinal >= 0", name="content_performance_association_member_ordinal"),
        sa.CheckConstraint(
            "performance_value >= 0", name="content_performance_association_member_value"
        ),
    )
    op.execute("""
        CREATE FUNCTION enforce_content_performance_association_lifecycle() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            IF TG_OP = 'INSERT' AND NOT NEW.is_frozen THEN RETURN NEW; END IF;
            IF TG_OP = 'UPDATE' AND NOT OLD.is_frozen AND NEW.is_frozen
               AND (to_jsonb(NEW) - 'is_frozen') = (to_jsonb(OLD) - 'is_frozen')
               AND (SELECT count(*) FROM content_performance_association_members
                    WHERE association_id = OLD.id) = NEW.member_count THEN RETURN NEW; END IF;
            RAISE EXCEPTION 'content performance association is immutable';
        END $$
    """)
    op.execute(
        "CREATE TRIGGER content_performance_association_immutable "
        "BEFORE INSERT OR UPDATE OR DELETE ON content_performance_associations "
        "FOR EACH ROW EXECUTE FUNCTION enforce_content_performance_association_lifecycle()"
    )
    op.execute("""
        CREATE FUNCTION enforce_content_performance_association_membership() RETURNS trigger
        LANGUAGE plpgsql AS $$ DECLARE frozen boolean; BEGIN
            IF TG_OP = 'INSERT' THEN
                SELECT is_frozen INTO frozen FROM content_performance_associations
                WHERE id = NEW.association_id FOR UPDATE;
                IF frozen IS FALSE AND EXISTS (
                    SELECT 1 FROM content_performance_associations p
                    JOIN comparable_performance_evidence e
                      ON e.id = NEW.performance_evidence_id
                    JOIN content_semantic_annotations a ON a.id = NEW.annotation_id
                    JOIN content_representations r ON r.id = NEW.representation_id
                    JOIN content_media_assets asset ON asset.id = r.media_asset_id
                    JOIN content_items item ON item.id = NEW.content_item_id
                    WHERE p.id = NEW.association_id
                      AND a.representation_id = r.id
                      AND e.representation_id = r.id
                      AND e.target_content_item_id = item.id
                      AND asset.content_item_id = item.id
                      AND item.social_account_id = p.social_account_id
                      AND e.creator_id = p.creator_id
                      AND e.social_account_id = p.social_account_id
                      AND e.provider = p.provider AND e.content_kind = p.content_kind
                      AND e.metric_name = p.metric_name AND e.metric_unit = p.metric_unit
                      AND e.horizon = p.horizon AND e.is_frozen
                      AND e.ratio_to_median = NEW.performance_value
                      AND e.target_published_at = NEW.published_at
                      AND NEW.published_at <= p.analysis_cutoff_published_at
                      AND p.performance_signal = 'ratio_to_baseline_median'
                      AND a.status = 'completed'
                      AND (
                          (p.feature = 'hook.present' AND
                           NEW.feature_value = (a.payload->'hook'->>'present')) OR
                          (p.feature = 'call_to_action.present' AND
                           NEW.feature_value = (a.payload->'call_to_action'->>'present')) OR
                          (p.feature = 'primary_topic' AND
                           NEW.feature_value = (a.payload->'primary_topic'->>'text'))
                      )
                      AND a.annotation_schema_version =
                          (p.definition->'semantic_producer'->>'annotation_schema_version')::int
                      AND a.provider = p.definition->'semantic_producer'->>'provider'
                      AND a.model = p.definition->'semantic_producer'->>'model'
                      AND a.runtime_version = p.definition->'semantic_producer'->>'runtime_version'
                      AND a.prompt_template_version =
                          (p.definition->'semantic_producer'->>'prompt_template_version')::int
                      AND a.config_version = p.definition->'semantic_producer'->>'config_version'
                      AND e.schema_version = (p.definition->>'performance_schema_version')::int
                      AND e.horizon_policy_version = (p.definition->>'horizon_policy_version')::int
                      AND e.comparison_policy_version =
                          (p.definition->>'comparison_policy_version')::int
                      AND e.metric_formula_version = (p.definition->>'metric_formula_version')::int
                ) THEN RETURN NEW; END IF;
            END IF;
            RAISE EXCEPTION 'content performance association membership is immutable';
        END $$
    """)
    op.execute(
        "CREATE TRIGGER content_performance_association_members_immutable "
        "BEFORE INSERT OR UPDATE OR DELETE ON content_performance_association_members "
        "FOR EACH ROW EXECUTE FUNCTION enforce_content_performance_association_membership()"
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM content_performance_associations)")
    ):
        raise RuntimeError("cannot downgrade while content performance associations exist")
    op.drop_table("content_performance_association_members")
    op.drop_index("ix_content_performance_association_scope")
    op.drop_table("content_performance_associations")
    op.execute("DROP FUNCTION enforce_content_performance_association_membership()")
    op.execute("DROP FUNCTION enforce_content_performance_association_lifecycle()")
