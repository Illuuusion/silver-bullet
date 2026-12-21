"""First system availability and frozen decision-time evaluation evidence."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0034_decision_time_evaluation"
down_revision = "0033_content_performance_associations"
branch_labels = None
depends_on = None


def _immutable(table: str) -> None:
    op.execute(f"""
        CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table}
        FOR EACH ROW EXECUTE FUNCTION reject_decision_source_mutation()
    """)


def _frozen(parent: str, child: str, count_column: str, foreign_key: str) -> None:
    op.execute(f"""
        CREATE FUNCTION enforce_{parent}_lifecycle() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            IF TG_OP = 'INSERT' AND NOT NEW.is_frozen THEN RETURN NEW; END IF;
            IF TG_OP = 'UPDATE' AND NOT OLD.is_frozen AND NEW.is_frozen
               AND (to_jsonb(NEW) - 'is_frozen') = (to_jsonb(OLD) - 'is_frozen')
               AND (SELECT count(*) FROM {child} WHERE {foreign_key} = OLD.id)
                   = NEW.{count_column} THEN RETURN NEW; END IF;
            RAISE EXCEPTION '{parent} is immutable';
        END $$
    """)
    op.execute(f"""
        CREATE TRIGGER {parent}_immutable BEFORE INSERT OR UPDATE OR DELETE ON {parent}
        FOR EACH ROW EXECUTE FUNCTION enforce_{parent}_lifecycle()
    """)
    op.execute(f"""
        CREATE FUNCTION enforce_{child}_lifecycle() RETURNS trigger
        LANGUAGE plpgsql AS $$ DECLARE frozen boolean; BEGIN
            IF TG_OP = 'INSERT' THEN
                SELECT is_frozen INTO frozen FROM {parent}
                WHERE id = NEW.{foreign_key} FOR UPDATE;
                IF frozen IS FALSE THEN RETURN NEW; END IF;
            END IF;
            RAISE EXCEPTION '{child} is immutable';
        END $$
    """)
    op.execute(f"""
        CREATE TRIGGER {child}_immutable BEFORE INSERT OR UPDATE OR DELETE ON {child}
        FOR EACH ROW EXECUTE FUNCTION enforce_{child}_lifecycle()
    """)


def upgrade() -> None:
    # No backfill: fetched_at/created_at on preexisting rows cannot prove first
    # system availability at the claimed instant.
    op.add_column("metric_snapshots", sa.Column("metric_available_at", sa.DateTime(timezone=True)))
    op.alter_column(
        "metric_snapshots", "metric_available_at", server_default=sa.text("clock_timestamp()")
    )
    for table in ("content_representations", "content_semantic_annotations"):
        op.add_column(table, sa.Column("available_at", sa.DateTime(timezone=True)))
        op.alter_column(table, "available_at", server_default=sa.text("clock_timestamp()"))
    op.create_index(
        "ix_metric_snapshot_as_of",
        "metric_snapshots",
        ["content_item_id", "metric_name", "metric_available_at"],
    )
    op.execute("""
        CREATE FUNCTION reject_decision_source_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            -- Parent lifecycle deletion (for example creator erasure) invokes FK
            -- cascades from a trigger. Direct row deletion remains forbidden.
            IF TG_OP = 'DELETE' AND pg_trigger_depth() > 1 THEN RETURN OLD; END IF;
            RAISE EXCEPTION 'canonical evaluation source is immutable';
        END $$
    """)
    _immutable("metric_snapshots")
    _immutable("content_representations")
    op.execute("""
        CREATE FUNCTION lock_representation_sources() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            PERFORM 1 FROM content_video_analyses
            WHERE id = NEW.video_analysis_id FOR UPDATE;
            IF NEW.transcript_id IS NOT NULL THEN
                PERFORM 1 FROM content_transcripts
                WHERE id = NEW.transcript_id FOR UPDATE;
            END IF;
            IF NEW.audio_analysis_id IS NOT NULL THEN
                PERFORM 1 FROM content_audio_analyses
                WHERE id = NEW.audio_analysis_id FOR UPDATE;
            END IF;
            IF NEW.ocr_analysis_id IS NOT NULL THEN
                PERFORM 1 FROM content_visual_ocr_analyses
                WHERE id = NEW.ocr_analysis_id FOR UPDATE;
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER content_representations_lock_sources
        BEFORE INSERT ON content_representations FOR EACH ROW
        EXECUTE FUNCTION lock_representation_sources()
    """)
    op.execute("""
        CREATE FUNCTION protect_metric_provider_payload() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            IF pg_trigger_depth() > 1 THEN
                IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
                RETURN NEW;
            END IF;
            IF EXISTS (SELECT 1 FROM metric_snapshots
                       WHERE provider_payload_id = OLD.id) THEN
                RAISE EXCEPTION 'referenced metric provider payload is immutable';
            END IF;
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER provider_payloads_metric_immutable
        BEFORE UPDATE OR DELETE ON provider_payloads FOR EACH ROW
        EXECUTE FUNCTION protect_metric_provider_payload()
    """)
    op.execute("""
        CREATE FUNCTION protect_represented_level_one_source() RETURNS trigger
        LANGUAGE plpgsql AS $$ DECLARE represented boolean; BEGIN
            IF TG_OP = 'DELETE' AND pg_trigger_depth() > 1 THEN RETURN OLD; END IF;
            CASE TG_TABLE_NAME
                WHEN 'content_video_analyses' THEN
                    SELECT EXISTS (SELECT 1 FROM content_representations
                                   WHERE video_analysis_id = OLD.id) INTO represented;
                WHEN 'content_audio_analyses' THEN
                    SELECT EXISTS (SELECT 1 FROM content_representations
                                   WHERE audio_analysis_id = OLD.id) INTO represented;
                WHEN 'content_visual_ocr_analyses' THEN
                    SELECT EXISTS (SELECT 1 FROM content_representations
                                   WHERE ocr_analysis_id = OLD.id) INTO represented;
                WHEN 'content_transcripts' THEN
                    SELECT EXISTS (SELECT 1 FROM content_representations
                                   WHERE transcript_id = OLD.id) INTO represented;
                WHEN 'content_video_cuts' THEN
                    SELECT EXISTS (SELECT 1 FROM content_representations
                                   WHERE video_analysis_id = OLD.video_analysis_id)
                    INTO represented;
                WHEN 'content_visual_ocr_frames' THEN
                    SELECT EXISTS (SELECT 1 FROM content_representations
                                   WHERE ocr_analysis_id = OLD.ocr_analysis_id)
                    INTO represented;
                WHEN 'content_transcript_segments' THEN
                    SELECT EXISTS (SELECT 1 FROM content_representations
                                   WHERE transcript_id = OLD.transcript_id)
                    INTO represented;
            END CASE;
            IF represented THEN
                RAISE EXCEPTION 'represented Level-1 source is immutable';
            END IF;
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            RETURN NEW;
        END $$
    """)
    for table in (
        "content_video_analyses",
        "content_audio_analyses",
        "content_visual_ocr_analyses",
        "content_transcripts",
        "content_video_cuts",
        "content_visual_ocr_frames",
        "content_transcript_segments",
    ):
        op.execute(f"""
            CREATE TRIGGER {table}_represented_immutable
            BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW
            EXECUTE FUNCTION protect_represented_level_one_source()
        """)
    # Once a representation names a parent analysis, its ordered child set is
    # frozen too. New children would otherwise change the exact source chain.
    op.execute("""
        CREATE FUNCTION protect_represented_level_one_child_insert() RETURNS trigger
        LANGUAGE plpgsql AS $$ DECLARE represented boolean; BEGIN
            CASE TG_TABLE_NAME
                WHEN 'content_video_cuts' THEN
                    PERFORM 1 FROM content_video_analyses
                    WHERE id = NEW.video_analysis_id FOR UPDATE;
                    SELECT EXISTS (SELECT 1 FROM content_representations
                                   WHERE video_analysis_id = NEW.video_analysis_id)
                    INTO represented;
                WHEN 'content_visual_ocr_frames' THEN
                    PERFORM 1 FROM content_visual_ocr_analyses
                    WHERE id = NEW.ocr_analysis_id FOR UPDATE;
                    SELECT EXISTS (SELECT 1 FROM content_representations
                                   WHERE ocr_analysis_id = NEW.ocr_analysis_id)
                    INTO represented;
                WHEN 'content_transcript_segments' THEN
                    PERFORM 1 FROM content_transcripts
                    WHERE id = NEW.transcript_id FOR UPDATE;
                    SELECT EXISTS (SELECT 1 FROM content_representations
                                   WHERE transcript_id = NEW.transcript_id)
                    INTO represented;
            END CASE;
            IF represented THEN
                RAISE EXCEPTION 'represented Level-1 source is immutable';
            END IF;
            RETURN NEW;
        END $$
    """)
    for table in (
        "content_video_cuts",
        "content_visual_ocr_frames",
        "content_transcript_segments",
    ):
        op.execute(f"""
            CREATE TRIGGER {table}_represented_insert_immutable
            BEFORE INSERT ON {table} FOR EACH ROW
            EXECUTE FUNCTION protect_represented_level_one_child_insert()
        """)

    op.create_table(
        "as_of_performance_baselines",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("creator_id", sa.Uuid(), sa.ForeignKey("creators.id"), nullable=False),
        sa.Column(
            "social_account_id", sa.Uuid(), sa.ForeignKey("social_accounts.id"), nullable=False
        ),
        sa.Column(
            "target_content_item_id", sa.Uuid(), sa.ForeignKey("content_items.id"), nullable=False
        ),
        sa.Column("decision_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("metric_name", sa.String(64), nullable=False),
        sa.Column("horizon", sa.String(16), nullable=False),
        sa.Column("median_value", sa.Numeric(30, 12)),
        sa.Column("unavailable_reason", sa.String(80)),
        sa.Column("member_count", sa.Integer(), nullable=False),
        sa.Column("decision_time_policy_version", sa.Integer(), nullable=False),
        sa.Column("availability_policy_version", sa.Integer(), nullable=False),
        sa.Column("baseline_policy_version", sa.Integer(), nullable=False),
        sa.Column("horizon_policy_version", sa.Integer(), nullable=False),
        sa.Column("is_frozen", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "decision_time_policy_version = 1 AND availability_policy_version = 1 "
            "AND baseline_policy_version = 1 AND horizon_policy_version = 1",
            name="as_of_performance_baseline_versions",
        ),
        sa.CheckConstraint("member_count >= 0", name="as_of_performance_baseline_count"),
        sa.UniqueConstraint("fingerprint", name="as_of_performance_baseline_fingerprint"),
    )
    op.create_index(
        "ix_as_of_baseline_target",
        "as_of_performance_baselines",
        ["social_account_id", "target_content_item_id", "metric_name", "horizon"],
    )
    op.create_table(
        "as_of_performance_baseline_members",
        sa.Column(
            "baseline_id",
            sa.Uuid(),
            sa.ForeignKey("as_of_performance_baselines.id"),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("content_item_id", sa.Uuid(), sa.ForeignKey("content_items.id"), nullable=False),
        sa.Column("snapshot_id", sa.Uuid(), sa.ForeignKey("metric_snapshots.id"), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("metric_value", sa.Numeric(30, 12), nullable=False),
        sa.UniqueConstraint("baseline_id", "content_item_id", name="as_of_baseline_member_content"),
        sa.CheckConstraint(
            "ordinal >= 0 AND metric_value >= 0", name="as_of_baseline_member_values"
        ),
    )
    op.create_table(
        "performance_example_manifests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("creator_id", sa.Uuid(), sa.ForeignKey("creators.id"), nullable=False),
        sa.Column(
            "social_account_id", sa.Uuid(), sa.ForeignKey("social_accounts.id"), nullable=False
        ),
        sa.Column("metric_name", sa.String(64), nullable=False),
        sa.Column("horizon", sa.String(16), nullable=False),
        sa.Column("semantic_producer", JSONB()),
        sa.Column("evaluation_cutoff", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decision_time_policy_version", sa.Integer(), nullable=False),
        sa.Column("availability_policy_version", sa.Integer(), nullable=False),
        sa.Column("feature_availability_policy_version", sa.Integer(), nullable=False),
        sa.Column("label_policy_version", sa.Integer(), nullable=False),
        sa.Column("split_policy_version", sa.Integer(), nullable=False),
        sa.Column("example_count", sa.Integer(), nullable=False),
        sa.Column("is_frozen", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "decision_time_policy_version = 1 AND availability_policy_version = 1 "
            "AND feature_availability_policy_version = 1 AND label_policy_version = 1 "
            "AND split_policy_version = 1",
            name="performance_example_manifest_versions",
        ),
        sa.CheckConstraint("example_count >= 0", name="performance_example_manifest_count"),
        sa.UniqueConstraint("fingerprint", name="performance_example_manifest_fingerprint"),
    )
    op.create_index(
        "ix_performance_manifest_scope",
        "performance_example_manifests",
        ["creator_id", "social_account_id", "evaluation_cutoff"],
    )
    op.create_table(
        "performance_examples",
        sa.Column(
            "manifest_id",
            sa.Uuid(),
            sa.ForeignKey("performance_example_manifests.id"),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("content_item_id", sa.Uuid(), sa.ForeignKey("content_items.id"), nullable=False),
        sa.Column("representation_id", sa.Uuid(), sa.ForeignKey("content_representations.id")),
        sa.Column("annotation_id", sa.Uuid(), sa.ForeignKey("content_semantic_annotations.id")),
        sa.Column("decision_time", sa.DateTime(timezone=True)),
        sa.Column("feature_available_at", sa.DateTime(timezone=True)),
        sa.Column("baseline_id", sa.Uuid(), sa.ForeignKey("as_of_performance_baselines.id")),
        sa.Column("baseline_available", sa.Boolean(), nullable=False),
        sa.Column("label_snapshot_id", sa.Uuid(), sa.ForeignKey("metric_snapshots.id")),
        sa.Column("label_observed_at", sa.DateTime(timezone=True)),
        sa.Column("label_available_at", sa.DateTime(timezone=True)),
        sa.Column("label_value", sa.Numeric(30, 12)),
        sa.Column("absolute_error", sa.Numeric(30, 12)),
        sa.Column("signed_error", sa.Numeric(30, 12)),
        sa.Column("missing_reason", sa.String(80)),
        sa.Column("split", sa.String(16)),
        sa.Column("media_sha256", sa.String(64)),
        sa.UniqueConstraint("manifest_id", "content_item_id", name="performance_example_content"),
        sa.CheckConstraint("ordinal >= 0", name="performance_example_ordinal"),
        sa.CheckConstraint(
            "split IS NULL OR split IN ('train', 'validation', 'test')",
            name="performance_example_split",
        ),
    )
    op.create_table(
        "semantic_human_labels",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column(
            "representation_id",
            sa.Uuid(),
            sa.ForeignKey("content_representations.id"),
            nullable=False,
        ),
        sa.Column("annotation_id", sa.Uuid(), sa.ForeignKey("content_semantic_annotations.id")),
        sa.Column("field", sa.String(40), nullable=False),
        sa.Column("label", sa.String(16), nullable=False),
        sa.Column("reviewer_id", sa.String(80), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("notes", sa.String(500)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("fingerprint", name="semantic_human_label_fingerprint"),
        sa.CheckConstraint("schema_version = 1", name="semantic_human_label_schema"),
        sa.CheckConstraint(
            "field IN ('hook.present', 'call_to_action.present', 'primary_topic_agreement')",
            name="semantic_human_label_field",
        ),
        sa.CheckConstraint(
            "(field IN ('hook.present', 'call_to_action.present') AND label IN ('true', 'false')) "
            "OR (field = 'primary_topic_agreement' AND label IN "
            "('agree', 'related', 'disagree', 'uncertain'))",
            name="semantic_human_label_value",
        ),
        sa.CheckConstraint(
            "(field = 'primary_topic_agreement' AND annotation_id IS NOT NULL) OR "
            "(field <> 'primary_topic_agreement' AND annotation_id IS NULL)",
            name="semantic_human_label_annotation_scope",
        ),
        sa.CheckConstraint("length(notes) <= 500", name="semantic_human_label_notes"),
    )
    op.create_index("ix_semantic_human_label_rep", "semantic_human_labels", ["representation_id"])
    _immutable("semantic_human_labels")
    _frozen(
        "as_of_performance_baselines",
        "as_of_performance_baseline_members",
        "member_count",
        "baseline_id",
    )
    _frozen("performance_example_manifests", "performance_examples", "example_count", "manifest_id")


def downgrade() -> None:
    for table in (
        "performance_example_manifests",
        "as_of_performance_baselines",
        "semantic_human_labels",
    ):
        if op.get_bind().scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table})")):
            raise RuntimeError(f"cannot downgrade while {table} contains rows")
    for table in (
        "content_video_cuts",
        "content_visual_ocr_frames",
        "content_transcript_segments",
    ):
        op.execute(f"DROP TRIGGER {table}_represented_insert_immutable ON {table}")
    op.execute("DROP FUNCTION protect_represented_level_one_child_insert()")
    op.drop_index("ix_semantic_human_label_rep")
    op.drop_table("semantic_human_labels")
    op.drop_table("performance_examples")
    op.drop_index("ix_performance_manifest_scope")
    op.drop_table("performance_example_manifests")
    op.drop_table("as_of_performance_baseline_members")
    op.drop_index("ix_as_of_baseline_target")
    op.drop_table("as_of_performance_baselines")
    for child, parent in (
        ("performance_examples", "performance_example_manifests"),
        ("as_of_performance_baseline_members", "as_of_performance_baselines"),
    ):
        op.execute(f"DROP FUNCTION enforce_{child}_lifecycle()")
        op.execute(f"DROP FUNCTION enforce_{parent}_lifecycle()")
    for table in (
        "content_video_analyses",
        "content_audio_analyses",
        "content_visual_ocr_analyses",
        "content_transcripts",
        "content_video_cuts",
        "content_visual_ocr_frames",
        "content_transcript_segments",
    ):
        op.execute(f"DROP TRIGGER {table}_represented_immutable ON {table}")
    op.execute("DROP FUNCTION protect_represented_level_one_source()")
    op.execute("DROP TRIGGER provider_payloads_metric_immutable ON provider_payloads")
    op.execute("DROP FUNCTION protect_metric_provider_payload()")
    op.execute("DROP TRIGGER content_representations_immutable ON content_representations")
    op.execute("DROP TRIGGER content_representations_lock_sources ON content_representations")
    op.execute("DROP FUNCTION lock_representation_sources()")
    op.execute("DROP TRIGGER metric_snapshots_immutable ON metric_snapshots")
    op.execute("DROP FUNCTION reject_decision_source_mutation()")
    op.drop_index("ix_metric_snapshot_as_of")
    op.drop_column("content_semantic_annotations", "available_at")
    op.drop_column("content_representations", "available_at")
    op.drop_column("metric_snapshots", "metric_available_at")
