"""Explicit process for dispatching durable workflow requests to Temporal."""

import asyncio

from app.config import get_settings
from app.content.speech_transcription import CONFIG_VERSION, MODEL_ID
from app.infrastructure.persistence.analysis_reconciliation import (
    AnalysisExecutionReconciler,
    run_analysis_reconciliation,
)
from app.infrastructure.persistence.credential_refresh_schedule import run_refresh_schedule
from app.infrastructure.persistence.decision_refresh import DispatchDecisionRefresh
from app.infrastructure.persistence.representation_assembly import DispatchRepresentationAssembly
from app.infrastructure.temporal import (
    TemporalAudioMeasurementLauncher,
    TemporalContentMetricsSyncLauncher,
    TemporalContentPageSyncLauncher,
    TemporalContentTranscriptionLauncher,
    TemporalCredentialRefreshLauncher,
    TemporalCredentialUpgradeLauncher,
    TemporalIncrementalContentSyncLauncher,
    TemporalInitialContentSyncLauncher,
    TemporalMediaAcquisitionLauncher,
    TemporalMediaMeasurementLauncher,
    TemporalMetricHorizonLauncher,
    TemporalRecentImportLauncher,
    TemporalVisualOcrLauncher,
    get_temporal_client,
)
from app.workflows.creator_studio_activities import StudioLauncher
from app.workflows.media_outbox import (
    MEDIA_ACQUISITION_REQUESTED,
    MEDIA_AUDIO_MEASUREMENT_REQUESTED,
    MEDIA_OCR_REQUESTED,
    MEDIA_TRANSCRIPTION_REQUESTED,
    MEDIA_VIDEO_MEASUREMENT_REQUESTED,
)
from app.workflows.outbox import ContentPageSyncOutboxDispatcher, MediaLauncher, run_dispatcher


async def main_async() -> None:
    client = await get_temporal_client()
    settings = get_settings()
    media_launchers: dict[str, MediaLauncher] = {
        MEDIA_ACQUISITION_REQUESTED: TemporalMediaAcquisitionLauncher(client),
        MEDIA_VIDEO_MEASUREMENT_REQUESTED: TemporalMediaMeasurementLauncher(client),
        MEDIA_AUDIO_MEASUREMENT_REQUESTED: TemporalAudioMeasurementLauncher(client),
    }
    if not settings.real_user_pilot_enabled:
        # The pilot image's Debian Tesseract does not match the pinned OCR
        # producer identity. Keep that identity gate; optional OCR is unavailable.
        media_launchers[MEDIA_OCR_REQUESTED] = TemporalVisualOcrLauncher(client)
    if (
        settings.stt_model_path is not None
        and settings.stt_model_id == MODEL_ID
        and settings.stt_config_version == CONFIG_VERSION
    ):
        media_launchers[MEDIA_TRANSCRIPTION_REQUESTED] = TemporalContentTranscriptionLauncher(
            client
        )
    dispatcher = ContentPageSyncOutboxDispatcher(
        TemporalContentPageSyncLauncher(client),
        TemporalInitialContentSyncLauncher(client),
        TemporalIncrementalContentSyncLauncher(client),
        TemporalContentMetricsSyncLauncher(client),
        media_launchers=media_launchers,
        recent_import_launcher=TemporalRecentImportLauncher(client),
        metric_horizon_launcher=TemporalMetricHorizonLauncher(client),
        studio_launcher=StudioLauncher(client)
        if (settings.creator_studio_enabled or settings.creator_processing_enabled)
        else None,
        representation_assembly=DispatchRepresentationAssembly(),
        decision_refresh=DispatchDecisionRefresh(),
        credential_upgrade_launcher=TemporalCredentialUpgradeLauncher(client),
        credential_refresh_launcher=(
            TemporalCredentialRefreshLauncher(client)
            if settings.instagram_refresh_enabled
            else None
        ),
    )
    async with asyncio.TaskGroup() as tasks:
        if settings.instagram_refresh_enabled:
            tasks.create_task(run_refresh_schedule())
        tasks.create_task(run_dispatcher(dispatcher))
        tasks.create_task(run_analysis_reconciliation(AnalysisExecutionReconciler(client)))


def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
