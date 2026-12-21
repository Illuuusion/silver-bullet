"""Explicit API composition for the Instagram connection endpoints."""

from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, HTTPException, status
from redis.asyncio import Redis

from app.analytics.content_feature_baselines import (
    BuildContentFeatureBaseline,
    GetLatestContentFeatureBaseline,
)
from app.analytics.content_intelligence_context import GetContentIntelligenceContext
from app.analytics.creator_feature_performance_patterns import (
    BuildCreatorFeaturePerformancePatterns,
    GetLatestCreatorFeaturePerformancePatterns,
)
from app.analytics.creator_profile_baselines import (
    BuildCreatorProfileBaseline,
    GetLatestCreatorProfileBaseline,
)
from app.analytics.performance_evidence import (
    ContentPerformanceEvidence,
    CreatorPerformanceEvidence,
)
from app.config import get_settings
from app.content.media_assets import ListContentMediaAssets, RegisterContentMediaAsset
from app.content.transcripts import (
    GetContentTranscriptEvidence,
    ListContentTranscriptEvidence,
    ListContentTranscripts,
    RegisterContentTranscript,
)
from app.content.visual_observations import (
    ListContentVisualObservations,
    RegisterContentVisualObservation,
)
from app.infrastructure.ffmpeg_media_intelligence import (
    FfmpegMediaStructureAnalyzer,
    LocalFilesystemMediaAssetSource,
)
from app.infrastructure.oauth_redis import RedisOAuthStateStore
from app.infrastructure.ollama_strategy_drafts import OllamaStrategyDraftProvider
from app.infrastructure.persistence.canonical_reads import SqlAlchemyCanonicalReadRepository
from app.infrastructure.persistence.content_brief_outcome_learning_uow import (
    SqlAlchemyContentBriefOutcomeLearningUnitOfWork,
)
from app.infrastructure.persistence.content_brief_outcome_learnings import (
    SqlAlchemyContentBriefOutcomeLearningReadRepository,
)
from app.infrastructure.persistence.content_brief_outcome_snapshot_uow import (
    SqlAlchemyContentBriefOutcomeSnapshotUnitOfWork,
)
from app.infrastructure.persistence.content_brief_outcome_snapshots import (
    SqlAlchemyContentBriefOutcomeSnapshotReadRepository,
)
from app.infrastructure.persistence.content_brief_planning_context import (
    SqlAlchemyContentBriefPlanningContextReadRepository,
)
from app.infrastructure.persistence.content_briefs import (
    SqlAlchemyContentBriefReadRepository,
    SqlAlchemyContentBriefUnitOfWork,
)
from app.infrastructure.persistence.content_feature_baseline_uow import (
    SqlAlchemyContentFeatureBaselineUnitOfWork,
)
from app.infrastructure.persistence.content_feature_baselines import (
    SqlAlchemyContentFeatureBaselineReadRepository,
)
from app.infrastructure.persistence.content_intelligence_context import (
    SqlAlchemyContentIntelligenceContextRepository,
)
from app.infrastructure.persistence.content_media_asset_uow import (
    SqlAlchemyContentMediaAssetUnitOfWork,
)
from app.infrastructure.persistence.content_media_assets import (
    SqlAlchemyContentMediaAssetReadRepository,
)
from app.infrastructure.persistence.content_sync_requests import (
    SqlAlchemyContentPageSyncRequestUnitOfWork,
)
from app.infrastructure.persistence.content_transcript_uow import (
    SqlAlchemyContentTranscriptUnitOfWork,
)
from app.infrastructure.persistence.content_transcripts import (
    SqlAlchemyContentTranscriptReadRepository,
)
from app.infrastructure.persistence.content_visual_observation_uow import (
    SqlAlchemyContentVisualObservationUnitOfWork,
)
from app.infrastructure.persistence.content_visual_observations import (
    SqlAlchemyContentVisualObservationReadRepository,
)
from app.infrastructure.persistence.creator_feature_performance_pattern_uow import (
    SqlAlchemyCreatorFeaturePerformancePatternUnitOfWork,
)
from app.infrastructure.persistence.creator_feature_performance_patterns import (
    SqlAlchemyCreatorFeaturePerformancePatternReadRepository,
)
from app.infrastructure.persistence.creator_profile_baseline_uow import (
    SqlAlchemyCreatorProfileBaselineUnitOfWork,
)
from app.infrastructure.persistence.creator_profile_baselines import (
    SqlAlchemyCreatorProfileBaselineReadRepository,
)
from app.infrastructure.persistence.initial_content_sync_requests import (
    SqlAlchemyInitialContentSyncRequestUnitOfWork,
)
from app.infrastructure.persistence.performance_evidence import (
    SqlAlchemyContentPerformanceEvidenceRepository,
)
from app.infrastructure.persistence.social_connections import SqlAlchemyConnectionUnitOfWork
from app.infrastructure.persistence.social_content import SqlAlchemyIngestionUnitOfWork
from app.infrastructure.persistence.strategy_draft_uow import SqlAlchemyStrategyDraftUnitOfWork
from app.infrastructure.persistence.strategy_drafts import SqlAlchemyStrategyDraftReadRepository
from app.infrastructure.persistence.strategy_proposal_uow import (
    SqlAlchemyCreatorStrategyProposalUnitOfWork,
)
from app.infrastructure.persistence.strategy_proposals import (
    SqlAlchemyCreatorStrategyProposalDetailReadRepository,
    SqlAlchemyCreatorStrategyProposalReadRepository,
    SqlAlchemyStrategyProposalContentBriefReadRepository,
    SqlAlchemyStrategyProposalOutcomeSnapshotReadRepository,
)
from app.infrastructure.platforms.instagram.oauth import (
    INSTAGRAM_PROVIDER,
    INSTAGRAM_REELS_INSIGHTS_SCOPES,
    InstagramOAuthConfig,
    InstagramOAuthProvider,
)
from app.infrastructure.token_vault import PostgresEncryptedTokenVault, TokenVaultConfigurationError
from app.planning.content_brief_outcome_evidence import GetContentBriefOutcomeEvidence
from app.planning.content_brief_outcome_intelligence_context import (
    GetContentBriefOutcomeIntelligenceContext,
)
from app.planning.content_brief_outcome_learnings import (
    CreateContentBriefOutcomeLearning,
    ListContentBriefOutcomeLearnings,
    ListCreatorOutcomeLearnings,
)
from app.planning.content_brief_outcome_snapshots import (
    CaptureContentBriefOutcomeSnapshot,
    GetLatestContentBriefOutcomeSnapshot,
)
from app.planning.content_brief_planning_context import GetContentBriefPlanningContext
from app.planning.content_briefs import (
    CreateContentBrief,
    ListContentBriefs,
    MarkContentBriefPublished,
    MarkContentBriefReady,
)
from app.planning.strategy_drafts import GenerateStrategyDraft, GetLatestStrategyDraft
from app.planning.strategy_proposals import (
    CreateCreatorStrategyProposal,
    GetCreatorStrategyProposalDetail,
    ListCreatorStrategyProposals,
    ListStrategyProposalContentBriefs,
    ListStrategyProposalOutcomeSnapshots,
)
from app.social.application.account_discovery import DiscoverConnectedSocialAccount
from app.social.application.connections import CompleteSocialConnection, StartSocialConnection
from app.social.application.content_listing import ListAndPersistSocialAccountContentPage
from app.social.application.content_metrics_sync_requests import RequestContentMetricsSync
from app.social.application.content_sync_requests import RequestContentPageSync
from app.social.application.incremental_content_sync_requests import RequestIncrementalContentSync
from app.social.application.initial_content_sync_requests import RequestInitialContentSync
from app.social.application.metrics import SyncContentMetrics
from app.social.application.read import CanonicalReadService


@dataclass(frozen=True, kw_only=True)
class InstagramConnectionApiConfig:
    provider: str
    redirect_uri: str
    scopes: tuple[str, ...]


async def get_development_creator_id(
    x_development_creator_id: Annotated[str | None, Header()] = None,
) -> UUID:
    """Temporary development boundary; replace with authenticated identity resolution."""

    settings = get_settings()
    if settings.legal_onboarding_enabled:
        raise HTTPException(403, "Use browser account authentication")
    if settings.environment != "development" or not settings.development_auth_enabled:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="Authentication integration is required outside development",
        )
    if x_development_creator_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="X-Development-Creator-Id is required in development",
        )
    try:
        return UUID(x_development_creator_id)
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="X-Development-Creator-Id must be a UUID",
        ) from error


@lru_cache
def get_instagram_oauth_provider() -> InstagramOAuthProvider:
    if (
        get_settings().instagram_integration_mode == "real"
        and not get_settings().instagram_contract_verified
    ):
        raise HTTPException(503, "Instagram connection is unavailable")
    return InstagramOAuthProvider(InstagramOAuthConfig.from_settings(get_settings()))


@lru_cache
def get_oauth_state_store() -> RedisOAuthStateStore:
    client = Redis.from_url(  # pyright: ignore[reportUnknownMemberType]
        get_settings().redis_url, decode_responses=True
    )
    return RedisOAuthStateStore(client)


@lru_cache
def get_runtime_token_vault() -> PostgresEncryptedTokenVault:
    key = get_settings().token_vault_master_key
    if key is None:
        raise TokenVaultConfigurationError("APP_TOKEN_VAULT_MASTER_KEY is required")
    return PostgresEncryptedTokenVault(key.get_secret_value())


def get_instagram_connection_api_config() -> InstagramConnectionApiConfig:
    redirect_uri = get_settings().instagram_redirect_uri
    if redirect_uri is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Instagram OAuth is not configured",
        )
    return InstagramConnectionApiConfig(
        provider=INSTAGRAM_PROVIDER,
        redirect_uri=redirect_uri,
        scopes=INSTAGRAM_REELS_INSIGHTS_SCOPES,
    )


def get_start_social_connection(
    provider: Annotated[InstagramOAuthProvider, Depends(get_instagram_oauth_provider)],
    state_store: Annotated[RedisOAuthStateStore, Depends(get_oauth_state_store)],
) -> StartSocialConnection:
    return StartSocialConnection(
        provider,
        state_store,
        state_ttl=timedelta(seconds=get_settings().oauth_state_ttl_seconds),
    )


def get_complete_social_connection(
    provider: Annotated[InstagramOAuthProvider, Depends(get_instagram_oauth_provider)],
    state_store: Annotated[RedisOAuthStateStore, Depends(get_oauth_state_store)],
    token_vault: Annotated[PostgresEncryptedTokenVault, Depends(get_runtime_token_vault)],
) -> CompleteSocialConnection:
    return CompleteSocialConnection(
        provider,
        state_store,
        token_vault,
        SqlAlchemyConnectionUnitOfWork(),
    )


def get_discover_connected_social_account(
    provider: Annotated[InstagramOAuthProvider, Depends(get_instagram_oauth_provider)],
    token_vault: Annotated[PostgresEncryptedTokenVault, Depends(get_runtime_token_vault)],
) -> DiscoverConnectedSocialAccount:
    return DiscoverConnectedSocialAccount(
        token_vault,
        provider,
        SqlAlchemyIngestionUnitOfWork(),
    )


def get_list_and_persist_social_account_content_page(
    provider: Annotated[InstagramOAuthProvider, Depends(get_instagram_oauth_provider)],
    token_vault: Annotated[PostgresEncryptedTokenVault, Depends(get_runtime_token_vault)],
) -> ListAndPersistSocialAccountContentPage:
    return ListAndPersistSocialAccountContentPage(
        token_vault,
        provider,
        SqlAlchemyIngestionUnitOfWork(),
    )


def get_request_content_page_sync() -> RequestContentPageSync:
    return RequestContentPageSync(SqlAlchemyContentPageSyncRequestUnitOfWork())


def get_request_initial_content_sync() -> RequestInitialContentSync:
    return RequestInitialContentSync(SqlAlchemyInitialContentSyncRequestUnitOfWork())


def get_request_incremental_content_sync() -> RequestIncrementalContentSync:
    return RequestIncrementalContentSync(SqlAlchemyInitialContentSyncRequestUnitOfWork())


def get_request_content_metrics_sync() -> RequestContentMetricsSync:
    return RequestContentMetricsSync(SqlAlchemyInitialContentSyncRequestUnitOfWork())


def get_sync_content_metrics(
    provider: Annotated[InstagramOAuthProvider, Depends(get_instagram_oauth_provider)],
    token_vault: Annotated[PostgresEncryptedTokenVault, Depends(get_runtime_token_vault)],
) -> SyncContentMetrics:
    return SyncContentMetrics(token_vault, provider, SqlAlchemyIngestionUnitOfWork())


def get_canonical_read_service() -> CanonicalReadService:
    return CanonicalReadService(SqlAlchemyCanonicalReadRepository())


def get_content_performance_evidence() -> ContentPerformanceEvidence:
    return ContentPerformanceEvidence(SqlAlchemyContentPerformanceEvidenceRepository())


def get_content_intelligence_context() -> GetContentIntelligenceContext:
    return GetContentIntelligenceContext(SqlAlchemyContentIntelligenceContextRepository())


def get_creator_performance_evidence() -> CreatorPerformanceEvidence:
    return CreatorPerformanceEvidence(SqlAlchemyContentPerformanceEvidenceRepository())


def get_latest_creator_profile_baseline() -> GetLatestCreatorProfileBaseline:
    return GetLatestCreatorProfileBaseline(SqlAlchemyCreatorProfileBaselineReadRepository())


def get_build_creator_profile_baseline() -> BuildCreatorProfileBaseline:
    return BuildCreatorProfileBaseline(
        CreatorPerformanceEvidence(SqlAlchemyContentPerformanceEvidenceRepository()),
        SqlAlchemyCreatorProfileBaselineUnitOfWork(),
    )


def get_build_creator_feature_performance_patterns() -> BuildCreatorFeaturePerformancePatterns:
    return BuildCreatorFeaturePerformancePatterns(
        SqlAlchemyCreatorFeaturePerformancePatternUnitOfWork()
    )


def get_latest_creator_feature_performance_patterns() -> GetLatestCreatorFeaturePerformancePatterns:
    return GetLatestCreatorFeaturePerformancePatterns(
        SqlAlchemyCreatorFeaturePerformancePatternReadRepository()
    )


def get_latest_content_feature_baseline() -> GetLatestContentFeatureBaseline:
    return GetLatestContentFeatureBaseline(SqlAlchemyContentFeatureBaselineReadRepository())


def get_build_content_feature_baseline() -> BuildContentFeatureBaseline:
    settings = get_settings()
    analyzer = (
        None
        if settings.media_analysis_local_root is None
        else FfmpegMediaStructureAnalyzer(
            LocalFilesystemMediaAssetSource(settings.media_analysis_local_root),
            timeout_seconds=settings.media_analysis_timeout_seconds,
            deadline_seconds=settings.media_analysis_deadline_seconds,
        )
    )
    return BuildContentFeatureBaseline(SqlAlchemyContentFeatureBaselineUnitOfWork(), analyzer)


def get_list_content_media_assets() -> ListContentMediaAssets:
    return ListContentMediaAssets(SqlAlchemyContentMediaAssetReadRepository())


def get_register_content_media_asset() -> RegisterContentMediaAsset:
    return RegisterContentMediaAsset(SqlAlchemyContentMediaAssetUnitOfWork())


def get_register_content_transcript() -> RegisterContentTranscript:
    return RegisterContentTranscript(SqlAlchemyContentTranscriptUnitOfWork())


def get_list_content_transcripts() -> ListContentTranscripts:
    return ListContentTranscripts(SqlAlchemyContentTranscriptReadRepository())


def get_content_transcript_evidence() -> GetContentTranscriptEvidence:
    return GetContentTranscriptEvidence(SqlAlchemyContentTranscriptReadRepository())


def get_list_content_transcript_evidence() -> ListContentTranscriptEvidence:
    return ListContentTranscriptEvidence(SqlAlchemyContentTranscriptReadRepository())


def get_register_content_visual_observation() -> RegisterContentVisualObservation:
    return RegisterContentVisualObservation(SqlAlchemyContentVisualObservationUnitOfWork())


def get_list_content_visual_observations() -> ListContentVisualObservations:
    return ListContentVisualObservations(SqlAlchemyContentVisualObservationReadRepository())


def get_create_content_brief() -> CreateContentBrief:
    return CreateContentBrief(SqlAlchemyContentBriefUnitOfWork())


def get_mark_content_brief_ready() -> MarkContentBriefReady:
    return MarkContentBriefReady(SqlAlchemyContentBriefUnitOfWork())


def get_mark_content_brief_published() -> MarkContentBriefPublished:
    return MarkContentBriefPublished(SqlAlchemyContentBriefUnitOfWork())


def get_list_content_briefs() -> ListContentBriefs:
    return ListContentBriefs(SqlAlchemyContentBriefReadRepository())


def get_content_brief_planning_context() -> GetContentBriefPlanningContext:
    return GetContentBriefPlanningContext(SqlAlchemyContentBriefPlanningContextReadRepository())


def get_content_brief_outcome_evidence() -> GetContentBriefOutcomeEvidence:
    return GetContentBriefOutcomeEvidence(
        SqlAlchemyContentBriefReadRepository(),
        ContentPerformanceEvidence(SqlAlchemyContentPerformanceEvidenceRepository()),
    )


def get_content_brief_outcome_intelligence_context() -> GetContentBriefOutcomeIntelligenceContext:
    return GetContentBriefOutcomeIntelligenceContext(
        SqlAlchemyContentBriefReadRepository(),
        GetContentIntelligenceContext(SqlAlchemyContentIntelligenceContextRepository()),
    )


def get_capture_content_brief_outcome_snapshot() -> CaptureContentBriefOutcomeSnapshot:
    return CaptureContentBriefOutcomeSnapshot(
        GetContentIntelligenceContext(SqlAlchemyContentIntelligenceContextRepository()),
        SqlAlchemyContentBriefOutcomeSnapshotUnitOfWork(),
    )


def get_latest_content_brief_outcome_snapshot() -> GetLatestContentBriefOutcomeSnapshot:
    return GetLatestContentBriefOutcomeSnapshot(
        SqlAlchemyContentBriefOutcomeSnapshotReadRepository()
    )


def get_create_content_brief_outcome_learning() -> CreateContentBriefOutcomeLearning:
    return CreateContentBriefOutcomeLearning(SqlAlchemyContentBriefOutcomeLearningUnitOfWork())


def get_list_content_brief_outcome_learnings() -> ListContentBriefOutcomeLearnings:
    return ListContentBriefOutcomeLearnings(SqlAlchemyContentBriefOutcomeLearningReadRepository())


def get_list_creator_outcome_learnings() -> ListCreatorOutcomeLearnings:
    return ListCreatorOutcomeLearnings(SqlAlchemyContentBriefOutcomeLearningReadRepository())


def get_create_creator_strategy_proposal() -> CreateCreatorStrategyProposal:
    return CreateCreatorStrategyProposal(SqlAlchemyCreatorStrategyProposalUnitOfWork())


def get_list_creator_strategy_proposals() -> ListCreatorStrategyProposals:
    return ListCreatorStrategyProposals(SqlAlchemyCreatorStrategyProposalReadRepository())


def get_generate_strategy_draft() -> GenerateStrategyDraft:
    settings = get_settings()
    if settings.llm_provider != "ollama":
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy draft provider is unavailable",
        )
    return GenerateStrategyDraft(
        OllamaStrategyDraftProvider(settings), SqlAlchemyStrategyDraftUnitOfWork()
    )


def get_latest_strategy_draft() -> GetLatestStrategyDraft:
    return GetLatestStrategyDraft(SqlAlchemyStrategyDraftReadRepository())


def get_list_strategy_proposal_content_briefs() -> ListStrategyProposalContentBriefs:
    return ListStrategyProposalContentBriefs(SqlAlchemyStrategyProposalContentBriefReadRepository())


def get_list_strategy_proposal_outcome_snapshots() -> ListStrategyProposalOutcomeSnapshots:
    return ListStrategyProposalOutcomeSnapshots(
        SqlAlchemyStrategyProposalOutcomeSnapshotReadRepository()
    )


def get_creator_strategy_proposal_detail() -> GetCreatorStrategyProposalDetail:
    return GetCreatorStrategyProposalDetail(SqlAlchemyCreatorStrategyProposalDetailReadRepository())


async def close_oauth_resources() -> None:
    if get_oauth_state_store.cache_info().currsize:
        await get_oauth_state_store().close()
