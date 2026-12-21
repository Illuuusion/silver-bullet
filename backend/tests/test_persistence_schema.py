from sqlalchemy.dialects.postgresql import JSONB

from app.content.models import (
    AsOfPerformanceBaseline,
    AsOfPerformanceBaselineMember,
    ComparablePerformanceEvidence,
    ComparablePerformanceEvidenceMember,
    ContentAudioAnalysis,
    ContentDataset,
    ContentDatasetMember,
    ContentFeatureBaseline,
    ContentItem,
    ContentMediaAsset,
    ContentPerformanceAssociation,
    ContentPerformanceAssociationMember,
    ContentRepresentation,
    ContentSemanticAnnotation,
    ContentTranscript,
    ContentTranscriptSegment,
    ContentVideoAnalysis,
    ContentVideoCut,
    ContentVisualObservation,
    ContentVisualOcrAnalysis,
    ContentVisualOcrFrame,
    MetricHorizonCollectionAttempt,
    PerformanceExample,
    PerformanceExampleManifest,
    SemanticHumanLabel,
)
from app.creators.models import (
    Creator,
    CreatorFeaturePerformancePattern,
    CreatorProfileBaseline,
)
from app.identity.models import AuthIdentity, LoginChallenge, User, UserSession
from app.infrastructure.database import Base
from app.infrastructure.persistence.analysis_execution import AnalysisExecution
from app.infrastructure.persistence.decision_refresh import DecisionRefresh
from app.infrastructure.persistence.decisions import DecisionRow
from app.infrastructure.persistence.legal import LegalDocument, LegalEvidence
from app.infrastructure.persistence.recommendations import GoalRow, RecommendationRow
from app.infrastructure.persistence.runtime_state import OutboxEvent, VaultSecret
from app.infrastructure.persistence.studio_models import (
    ReelProfileRow,
    ScriptRevision,
    StudioJob,
    StudioNote,
)
from app.infrastructure.persistence.trend_library import SavedTrend
from app.planning.models import (
    ContentBrief,
    ContentBriefOutcomeLearning,
    ContentBriefOutcomeSnapshot,
    CreatorStrategyProposal,
    StrategyDraft,
)
from app.social.import_models import RecentContentImport
from app.social.models import ProviderPayload, SocialAccount, SocialConnection


def test_canonical_social_content_tables_are_registered() -> None:
    assert SavedTrend.__tablename__ == "saved_trends"
    assert LegalDocument.__tablename__ == "legal_documents"
    assert LegalEvidence.__tablename__ == "legal_evidence"
    assert StudioNote.__tablename__ == "studio_notes"
    assert StudioJob.__tablename__ == "studio_jobs"
    assert ReelProfileRow.__tablename__ == "reel_profiles"
    assert ScriptRevision.__tablename__ == "studio_script_revisions"
    assert DecisionRefresh.__tablename__ == "decision_refreshes"
    assert AnalysisExecution.__tablename__ == "analysis_executions"
    assert User.__tablename__ == "users"
    assert AuthIdentity.__tablename__ == "auth_identities"
    assert UserSession.__tablename__ == "user_sessions"
    assert LoginChallenge.__tablename__ == "login_challenges"
    assert Creator.__tablename__ == "creators"
    assert CreatorProfileBaseline.__tablename__ == "creator_profile_baselines"
    assert CreatorFeaturePerformancePattern.__tablename__ == "creator_feature_performance_patterns"
    assert SocialAccount.__tablename__ == "social_accounts"
    assert RecentContentImport.__tablename__ == "recent_content_imports"
    assert ContentItem.__tablename__ == "content_items"
    assert MetricHorizonCollectionAttempt.__tablename__ == "metric_horizon_collection_attempts"
    assert ComparablePerformanceEvidence.__tablename__ == "comparable_performance_evidence"
    assert AsOfPerformanceBaseline.__tablename__ == "as_of_performance_baselines"
    assert AsOfPerformanceBaselineMember.__tablename__ == "as_of_performance_baseline_members"
    assert PerformanceExampleManifest.__tablename__ == "performance_example_manifests"
    assert PerformanceExample.__tablename__ == "performance_examples"
    assert SemanticHumanLabel.__tablename__ == "semantic_human_labels"
    assert (
        ComparablePerformanceEvidenceMember.__tablename__
        == "comparable_performance_evidence_members"
    )
    assert ContentFeatureBaseline.__tablename__ == "content_feature_baselines"
    assert ContentMediaAsset.__tablename__ == "content_media_assets"
    assert ContentRepresentation.__tablename__ == "content_representations"
    assert "available_at" in ContentRepresentation.__table__.columns
    assert ContentDataset.__tablename__ == "content_datasets"
    assert ContentDatasetMember.__tablename__ == "content_dataset_members"
    assert ContentSemanticAnnotation.__tablename__ == "content_semantic_annotations"
    assert "available_at" in ContentSemanticAnnotation.__table__.columns
    assert ContentPerformanceAssociation.__tablename__ == "content_performance_associations"
    assert (
        ContentPerformanceAssociationMember.__tablename__
        == "content_performance_association_members"
    )
    assert "is_frozen" in Base.metadata.tables["content_datasets"].c
    assert ContentTranscript.__tablename__ == "content_transcripts"
    assert ContentTranscriptSegment.__tablename__ == "content_transcript_segments"
    assert ContentVideoAnalysis.__tablename__ == "content_video_analyses"
    assert ContentVideoCut.__tablename__ == "content_video_cuts"
    assert ContentAudioAnalysis.__tablename__ == "content_audio_analyses"
    assert ContentVisualOcrAnalysis.__tablename__ == "content_visual_ocr_analyses"
    assert ContentVisualOcrFrame.__tablename__ == "content_visual_ocr_frames"
    assert ContentVisualObservation.__tablename__ == "content_visual_observations"
    assert ProviderPayload.__tablename__ == "provider_payloads"
    assert SocialConnection.__tablename__ == "social_connections"
    assert VaultSecret.__tablename__ == "vault_secrets"
    assert OutboxEvent.__tablename__ == "outbox_events"
    assert ContentBrief.__tablename__ == "content_briefs"
    assert ContentBriefOutcomeSnapshot.__tablename__ == "content_brief_outcome_snapshots"
    assert ContentBriefOutcomeLearning.__tablename__ == "content_brief_outcome_learnings"
    assert CreatorStrategyProposal.__tablename__ == "creator_strategy_proposals"
    assert StrategyDraft.__tablename__ == "strategy_drafts"
    assert DecisionRow.__tablename__ == "decisions"
    assert GoalRow.__tablename__ == "creator_goal_versions"
    assert RecommendationRow.__tablename__ == "reel_recommendations"
    assert {
        "published_content_item_id",
        "source_outcome_learning_id",
        "source_strategy_proposal_id",
    } <= set(Base.metadata.tables["content_briefs"].c.keys())
    assert set(Base.metadata.tables) == {
        "saved_trends",
        "legal_documents",
        "legal_evidence",
        "studio_notes",
        "studio_jobs",
        "reel_profiles",
        "studio_script_revisions",
        "creator_goal_versions",
        "reel_recommendations",
        "analysis_executions",
        "users",
        "workspace_account_preferences",
        "legacy_artifact_accounts",
        "auth_identities",
        "user_sessions",
        "login_challenges",
        "creators",
        "creator_profile_baselines",
        "creator_feature_performance_patterns",
        "social_accounts",
        "recent_content_imports",
        "social_account_sync_states",
        "content_items",
        "content_feature_baselines",
        "content_media_assets",
        "content_representations",
        "content_datasets",
        "content_dataset_members",
        "content_semantic_annotations",
        "content_transcripts",
        "content_transcript_segments",
        "content_video_analyses",
        "content_video_cuts",
        "content_audio_analyses",
        "content_visual_ocr_analyses",
        "content_visual_ocr_frames",
        "content_visual_observations",
        "metric_snapshots",
        "as_of_performance_baselines",
        "as_of_performance_baseline_members",
        "performance_example_manifests",
        "performance_examples",
        "semantic_human_labels",
        "metric_horizon_collection_attempts",
        "comparable_performance_evidence",
        "comparable_performance_evidence_members",
        "content_performance_associations",
        "content_performance_association_members",
        "provider_payloads",
        "social_connections",
        "vault_secrets",
        "outbox_events",
        "content_briefs",
        "content_brief_outcome_snapshots",
        "content_brief_outcome_learnings",
        "creator_strategy_proposals",
        "strategy_drafts",
        "decisions",
        "decision_refreshes",
    }


def test_visual_ocr_frame_bounds_are_registered() -> None:
    frames = Base.metadata.tables["content_visual_ocr_frames"]
    names = {constraint.name for constraint in frames.constraints}
    assert "ck_content_visual_ocr_frames_ocr_frame_text_chars" in names
    assert "ck_content_visual_ocr_frames_ocr_frame_text_bytes" in names


def test_metric_horizon_collection_attempts_are_unique_per_content_horizon() -> None:
    attempts = Base.metadata.tables["metric_horizon_collection_attempts"]
    assert {foreign_key.column.table.name for foreign_key in attempts.foreign_keys} == {
        "content_items"
    }
    assert "metric_horizon_collection_attempt_identity" in {
        constraint.name for constraint in attempts.constraints
    }


def test_content_media_assets_have_canonical_fk_uniqueness_and_ordering() -> None:
    assets = Base.metadata.tables["content_media_assets"]
    assert {foreign_key.column.table.name for foreign_key in assets.foreign_keys} == {
        "content_items"
    }
    assert "content_media_asset_item_sha256" in {
        constraint.name for constraint in assets.constraints
    }
    assert "content_media_asset_source_reference" in {
        constraint.name for constraint in assets.constraints
    }
    assert "ck_content_media_assets_content_media_asset_storage_identity" in {
        constraint.name for constraint in assets.constraints
    }
    assert {
        "source_url",
        "acquisition_state",
        "storage_key",
        "content_type",
        "byte_size",
        "sha256",
        "width",
        "height",
        "duration_seconds",
        "updated_at",
    } <= set(assets.c.keys())
    assert "content_media_asset_item_created" in {index.name for index in assets.indexes}


def test_content_transcripts_have_media_fk_uniqueness_and_ordering() -> None:
    transcripts = Base.metadata.tables["content_transcripts"]
    assert {foreign_key.column.table.name for foreign_key in transcripts.foreign_keys} == {
        "content_media_assets"
    }
    assert {"content_transcript_manual_identity", "content_transcript_stt_identity"} <= {
        index.name for index in transcripts.indexes
    }
    segments = Base.metadata.tables["content_transcript_segments"]
    assert {foreign_key.column.table.name for foreign_key in segments.foreign_keys} == {
        "content_transcripts"
    }
    assert "content_transcript_segment_order" in {
        constraint.name for constraint in segments.constraints
    }
    assert "content_transcript_asset_created" in {index.name for index in transcripts.indexes}


def test_content_visual_observations_have_media_fk_uniqueness_and_timeline_ordering() -> None:
    observations = Base.metadata.tables["content_visual_observations"]
    assert {foreign_key.column.table.name for foreign_key in observations.foreign_keys} == {
        "content_media_assets"
    }
    assert "content_visual_observation_idempotency" in {
        constraint.name for constraint in observations.constraints
    }
    assert "content_visual_observation_asset_timeline" in {
        index.name for index in observations.indexes
    }


def test_provider_identity_and_metric_snapshot_constraints_are_present() -> None:
    social_account_constraints = {
        constraint.name for constraint in Base.metadata.tables["social_accounts"].constraints
    }
    content_item_constraints = {
        constraint.name for constraint in Base.metadata.tables["content_items"].constraints
    }
    metric_snapshot_constraints = {
        constraint.name for constraint in Base.metadata.tables["metric_snapshots"].constraints
    }

    assert "social_account_provider_identity" in social_account_constraints
    assert "ck_social_accounts_social_account_platform" in social_account_constraints
    assert "content_item_provider_identity" in content_item_constraints
    assert "ck_content_items_content_item_platform" in content_item_constraints
    assert "ck_content_items_content_item_kind" in content_item_constraints
    assert "metric_snapshot_observation" in metric_snapshot_constraints


def test_raw_provider_payloads_and_metric_evidence_are_traceable() -> None:
    payloads = Base.metadata.tables["provider_payloads"]
    snapshots = Base.metadata.tables["metric_snapshots"]

    assert isinstance(payloads.c.payload.type, JSONB)
    assert {"provider_api_version", "fetched_at", "payload_sha256"} <= set(payloads.c.keys())
    assert {"content_item_id", "provider_payload_id", "observed_at", "fetched_at"} <= set(
        snapshots.c.keys()
    )


def test_social_account_has_queryable_account_type_metadata() -> None:
    accounts = Base.metadata.tables["social_accounts"]
    assert "account_type" in accounts.c


def test_social_connections_store_only_secret_references() -> None:
    connections = Base.metadata.tables["social_connections"]
    assert {"access_token_secret_ref", "refresh_token_secret_ref"} <= set(connections.c.keys())
    assert "access_token" not in connections.c
    assert "refresh_token" not in connections.c


def test_content_brief_outcome_snapshots_are_versioned_json_evidence() -> None:
    snapshots = Base.metadata.tables["content_brief_outcome_snapshots"]
    constraint_names = {constraint.name for constraint in snapshots.constraints}

    assert isinstance(snapshots.c.evidence.type, JSONB)
    assert {"creator_id", "content_brief_id", "published_content_item_id", "version"} <= set(
        snapshots.c.keys()
    )
    assert "content_brief_outcome_snapshot_version" in constraint_names


def test_content_brief_outcome_learnings_have_owned_references_and_ordering_index() -> None:
    learnings = Base.metadata.tables["content_brief_outcome_learnings"]
    foreign_key_targets = {foreign_key.column.table.name for foreign_key in learnings.foreign_keys}

    assert {
        "creator_id",
        "content_brief_id",
        "outcome_snapshot_id",
        "what_worked",
        "what_to_change",
        "created_at",
    } <= set(learnings.c.keys())
    assert foreign_key_targets == {
        "creators",
        "content_briefs",
        "content_brief_outcome_snapshots",
    }
    assert "content_brief_outcome_learning_brief_created" in {
        index.name for index in learnings.indexes
    }


def test_content_briefs_reference_outcome_learnings_without_copying_them() -> None:
    briefs = Base.metadata.tables["content_briefs"]

    assert {
        foreign_key.column.table.name
        for foreign_key in briefs.c.source_outcome_learning_id.foreign_keys
    } == {"content_brief_outcome_learnings"}
    assert {
        foreign_key.column.table.name
        for foreign_key in briefs.c.source_strategy_proposal_id.foreign_keys
    } == {"creator_strategy_proposals"}
