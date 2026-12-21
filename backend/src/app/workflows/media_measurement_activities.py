"""Temporal Activity owning stored-video technical measurement I/O."""

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.config import get_settings
from app.content.media_analysis_artifacts import (
    MediaAnalysisIdentityConflictError,
    MediaAnalysisSourceChangedError,
    MediaAnalysisValidationError,
    PersistLevelOneMediaAnalyses,
    VideoAnalysisInput,
)
from app.content.media_measurements import (
    MeasureStoredVideoTechnicalMetadata,
    VideoMeasurementAssetNotFoundError,
    VideoMeasurementAssetNotStoredError,
    VideoMeasurementCorruptMediaError,
    VideoMeasurementIntegrityError,
    VideoMeasurementPermanentError,
    VideoMeasurementWrongMediaKindError,
)
from app.infrastructure.object_storage import S3ObjectStorage
from app.infrastructure.persistence.media_analysis_uow import SqlAlchemyMediaAnalysisUnitOfWork
from app.infrastructure.persistence.media_measurement_assets import (
    SqlAlchemyMediaMeasurementAssetInspector,
)
from app.infrastructure.studio_resource import local_media_resource
from app.infrastructure.video_probe import FfmpegVideoCutDetector, FfprobeVideoProbe
from app.workflows.media_measurement import (
    CURRENT_MEDIA_MEASUREMENT_VERSION,
    MEASURE_STORED_VIDEO_TECHNICAL_ACTIVITY,
    MediaMeasurementWorkflowInput,
    MediaMeasurementWorkflowResult,
)


class MeasureStoredVideoTechnicalActivities:
    """Keep database, object storage, files, and ffprobe outside workflow code."""

    def __init__(
        self,
        service: MeasureStoredVideoTechnicalMetadata | None = None,
        writer: PersistLevelOneMediaAnalyses | None = None,
    ) -> None:
        settings = get_settings()
        self._service = service or MeasureStoredVideoTechnicalMetadata(
            SqlAlchemyMediaMeasurementAssetInspector(),
            S3ObjectStorage(
                endpoint_url=settings.s3_endpoint_url,
                access_key=settings.s3_access_key,
                secret_key=settings.s3_secret_key,
                bucket=settings.s3_bucket,
            ),
            FfprobeVideoProbe(),
            FfmpegVideoCutDetector(),
            max_bytes=settings.media_download_max_bytes,
        )
        self._writer = writer or PersistLevelOneMediaAnalyses(SqlAlchemyMediaAnalysisUnitOfWork())

    @activity.defn(name=MEASURE_STORED_VIDEO_TECHNICAL_ACTIVITY)
    @local_media_resource
    async def measure_stored_video_technical(
        self, data: MediaMeasurementWorkflowInput
    ) -> MediaMeasurementWorkflowResult:
        if data.measurement_version != CURRENT_MEDIA_MEASUREMENT_VERSION:
            raise ApplicationError(
                "Measurement version is unsupported",
                type="MediaMeasurementUnsupportedMeasurementVersionError",
                non_retryable=True,
            )
        try:
            asset, technical_measurement, cut_measurement = await self._service.execute(
                data.content_media_asset_id
            )
        except VideoMeasurementPermanentError as error:
            raise ApplicationError(
                "Stored video measurement cannot be completed",
                type=media_measurement_error_type(error),
                non_retryable=True,
            ) from error
        try:
            await self._writer.video(
                VideoAnalysisInput(
                    source_revision=data.source_revision if data.generation else None,
                    source_sha256=(data.source_sha256 if data.generation else asset.sha256) or "",
                    measurement_version=data.measurement_version,
                    config_version="scene-0.30",
                    technical=technical_measurement,
                    cuts=cut_measurement,
                )
            )
        except (
            MediaAnalysisSourceChangedError,
            MediaAnalysisIdentityConflictError,
            MediaAnalysisValidationError,
        ) as error:
            raise ApplicationError(
                "Video artifact cannot be persisted", type=type(error).__name__, non_retryable=True
            ) from error
        return MediaMeasurementWorkflowResult(
            asset_id=asset.asset_id,
            content_item_id=asset.content_item_id,
            measurement_version=data.measurement_version,
            technical_measurement=technical_measurement,
            cut_measurement=cut_measurement,
        )


def media_measurement_error_type(error: VideoMeasurementPermanentError) -> str:
    if isinstance(error, VideoMeasurementAssetNotFoundError):
        return "MediaMeasurementAssetNotFoundError"
    if isinstance(error, VideoMeasurementAssetNotStoredError):
        return "MediaMeasurementAssetNotStoredError"
    if isinstance(error, VideoMeasurementWrongMediaKindError):
        return "MediaMeasurementWrongMediaKindError"
    if isinstance(error, VideoMeasurementIntegrityError):
        return "MediaMeasurementIntegrityError"
    if isinstance(error, VideoMeasurementCorruptMediaError):
        return "MediaMeasurementCorruptMediaError"
    return "MediaMeasurementInvalidInputError"
