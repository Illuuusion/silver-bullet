"""Explicit Temporal worker process for social ingestion workflows."""

import asyncio
from collections.abc import Callable
from typing import Any

from temporalio.worker import Worker

from app.config import get_settings
from app.infrastructure.persistence.social_content import SqlAlchemyIngestionUnitOfWork
from app.infrastructure.platforms.instagram.oauth import (
    InstagramOAuthConfig,
    InstagramOAuthProvider,
)
from app.infrastructure.recent_import_runtime import build_recent_import
from app.infrastructure.temporal import get_temporal_client
from app.infrastructure.token_vault import PostgresEncryptedTokenVault, TokenVaultConfigurationError
from app.social.application.content_listing import ListAndPersistSocialAccountContentPage
from app.social.application.metrics import SyncContentMetrics
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.audio_measurement import AudioMeasurementWorkflow
from app.workflows.audio_measurement_activities import MeasureStoredAudioActivities
from app.workflows.content_metrics_sync import SyncSocialAccountContentMetricsWorkflow
from app.workflows.content_metrics_sync_activities import ContentMetricsSyncActivities
from app.workflows.content_page_sync import (
    CONTENT_INGESTION_TASK_QUEUE,
    SyncSocialAccountContentPageWorkflow,
)
from app.workflows.content_page_sync_activities import ContentPageSyncActivities
from app.workflows.credential_refresh import CredentialRefreshWorkflow
from app.workflows.credential_refresh_activities import CredentialRefreshActivities
from app.workflows.credential_upgrade import CredentialUpgradeWorkflow
from app.workflows.credential_upgrade_activities import CredentialUpgradeActivities
from app.workflows.incremental_content_sync import IncrementalSocialAccountContentSyncWorkflow
from app.workflows.initial_content_sync import InitialSocialAccountContentSyncWorkflow
from app.workflows.media_acquisition import MediaAcquisitionWorkflow
from app.workflows.media_acquisition_activities import MediaAcquisitionActivities
from app.workflows.media_measurement import MediaMeasurementWorkflow
from app.workflows.media_measurement_activities import MeasureStoredVideoTechnicalActivities
from app.workflows.metric_horizon_collection import MetricHorizonCollectionWorkflow
from app.workflows.metric_horizon_collection_activities import MetricHorizonCollectionActivities
from app.workflows.recent_import import RecentContentImportWorkflow
from app.workflows.recent_import_activities import RecentImportActivities
from app.workflows.sync_state_activities import ContentSyncStateActivities


def build_content_page_sync_activities() -> ContentPageSyncActivities:
    if (
        get_settings().instagram_integration_mode == "real"
        and not get_settings().instagram_contract_verified
    ):
        raise ValueError("Instagram ingestion requires verified contract")
    key = get_settings().token_vault_master_key
    if key is None:
        raise TokenVaultConfigurationError("APP_TOKEN_VAULT_MASTER_KEY is required")
    return ContentPageSyncActivities(
        ListAndPersistSocialAccountContentPage(
            PostgresEncryptedTokenVault(key.get_secret_value()),
            InstagramOAuthProvider(InstagramOAuthConfig.from_settings(get_settings())),
            SqlAlchemyIngestionUnitOfWork(),
        )
    )


def build_content_metrics_sync_activities() -> ContentMetricsSyncActivities:
    if (
        get_settings().instagram_integration_mode == "real"
        and not get_settings().instagram_contract_verified
    ):
        raise ValueError("Instagram ingestion requires verified contract")
    key = get_settings().token_vault_master_key
    if key is None:
        raise TokenVaultConfigurationError("APP_TOKEN_VAULT_MASTER_KEY is required")
    return ContentMetricsSyncActivities(
        SyncContentMetrics(
            PostgresEncryptedTokenVault(key.get_secret_value()),
            InstagramOAuthProvider(InstagramOAuthConfig.from_settings(get_settings())),
            SqlAlchemyIngestionUnitOfWork(),
        )
    )


async def run_worker() -> None:
    client = await get_temporal_client()
    media_measurement_activities = MeasureStoredVideoTechnicalActivities()
    audio_measurement_activities = MeasureStoredAudioActivities()
    acquisition_activities = MediaAcquisitionActivities()
    workflows: list[type] = [
        CredentialUpgradeWorkflow,
        CredentialRefreshWorkflow,
        RecentContentImportWorkflow,
        MediaMeasurementWorkflow,
        AudioMeasurementWorkflow,
        MediaAcquisitionWorkflow,
    ]
    registered: list[Callable[..., Any]] = [
        CredentialUpgradeActivities().upgrade,
        CredentialRefreshActivities().refresh,
        RecentImportActivities(build_recent_import).page,
        RecentImportActivities(build_recent_import).checkpoint,
        RecentImportActivities(build_recent_import).fail,
        AnalysisStatusActivities().record_analysis_execution,
        media_measurement_activities.measure_stored_video_technical,
        audio_measurement_activities.measure_stored_audio_technical,
        acquisition_activities.acquire_content_media_asset,
    ]
    if get_settings().instagram_integration_mode != "mock":
        activities = build_content_page_sync_activities()
        metrics_activities = build_content_metrics_sync_activities()
        horizon_activities = MetricHorizonCollectionActivities(metrics_activities)
        sync_state_activities = ContentSyncStateActivities()
        workflows.extend(
            [
                SyncSocialAccountContentPageWorkflow,
                InitialSocialAccountContentSyncWorkflow,
                IncrementalSocialAccountContentSyncWorkflow,
                SyncSocialAccountContentMetricsWorkflow,
                MetricHorizonCollectionWorkflow,
            ]
        )
        registered.extend(
            [
                activities.sync_social_account_content_page,
                sync_state_activities.load_content_sync_state,
                sync_state_activities.complete_content_sync_state,
                metrics_activities.select_content_metrics,
                metrics_activities.sync_content_metrics,
                horizon_activities.get_metric_horizon_content,
                horizon_activities.collect_metric_horizon,
            ]
        )
    worker = Worker(
        client,
        task_queue=CONTENT_INGESTION_TASK_QUEUE,
        workflows=workflows,
        activities=registered,
        max_concurrent_activities=2,
        max_concurrent_activity_task_polls=2,
    )
    await worker.run()


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
