"""I/O boundary for deterministic audio measurement."""

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.config import get_settings
from app.content.audio_measurements import MeasureStoredAudioTechnicalMetadata
from app.content.media_analysis_artifacts import (
    AudioAnalysisInput,
    MediaAnalysisIdentityConflictError,
    MediaAnalysisSourceChangedError,
    MediaAnalysisValidationError,
    PersistLevelOneMediaAnalyses,
)
from app.content.media_measurements import VideoMeasurementPermanentError
from app.infrastructure.audio_probe import FfmpegAudioAnalyzer
from app.infrastructure.object_storage import S3ObjectStorage
from app.infrastructure.persistence.media_analysis_uow import SqlAlchemyMediaAnalysisUnitOfWork
from app.infrastructure.persistence.media_measurement_assets import (
    SqlAlchemyMediaMeasurementAssetInspector,
)
from app.infrastructure.studio_resource import local_media_resource
from app.workflows.audio_measurement import (
    CURRENT_AUDIO_MEASUREMENT_VERSION,
    MEASURE_STORED_AUDIO_ACTIVITY,
    AudioMeasurementWorkflowInput,
    AudioMeasurementWorkflowResult,
)
from app.workflows.media_measurement_activities import media_measurement_error_type


class MeasureStoredAudioActivities:
    def __init__(
        self,
        service: MeasureStoredAudioTechnicalMetadata | None = None,
        writer: PersistLevelOneMediaAnalyses | None = None,
    ) -> None:
        settings = get_settings()
        self._service = service or MeasureStoredAudioTechnicalMetadata(
            SqlAlchemyMediaMeasurementAssetInspector(),
            S3ObjectStorage(
                endpoint_url=settings.s3_endpoint_url,
                access_key=settings.s3_access_key,
                secret_key=settings.s3_secret_key,
                bucket=settings.s3_bucket,
            ),
            FfmpegAudioAnalyzer(),
            max_bytes=settings.media_download_max_bytes,
        )
        self._writer = writer or PersistLevelOneMediaAnalyses(SqlAlchemyMediaAnalysisUnitOfWork())

    @activity.defn(name=MEASURE_STORED_AUDIO_ACTIVITY)
    @local_media_resource
    async def measure_stored_audio_technical(
        self, data: AudioMeasurementWorkflowInput
    ) -> AudioMeasurementWorkflowResult:
        if data.measurement_version != CURRENT_AUDIO_MEASUREMENT_VERSION:
            raise ApplicationError(
                "Audio measurement version is unsupported",
                type="AudioMeasurementUnsupportedVersionError",
                non_retryable=True,
            )
        try:
            asset, measured = await self._service.execute(data.content_media_asset_id)
        except VideoMeasurementPermanentError as error:
            raise ApplicationError(
                "Stored audio measurement cannot be completed",
                type=media_measurement_error_type(error),
                non_retryable=True,
            ) from error
        try:
            await self._writer.audio(
                AudioAnalysisInput(
                    source_revision=data.source_revision if data.generation else None,
                    source_sha256=(data.source_sha256 if data.generation else asset.sha256) or "",
                    measurement_version=data.measurement_version,
                    config_version="first-audio-samples-silence-50db-0.25s",
                    measured=measured,
                )
            )
        except (
            MediaAnalysisSourceChangedError,
            MediaAnalysisIdentityConflictError,
            MediaAnalysisValidationError,
        ) as error:
            raise ApplicationError(
                "Audio artifact cannot be persisted", type=type(error).__name__, non_retryable=True
            ) from error
        return AudioMeasurementWorkflowResult(
            asset_id=data.content_media_asset_id,
            content_item_id=asset.content_item_id,
            measurement_version=data.measurement_version,
            audio_measurement=measured,
        )
