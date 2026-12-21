"""I/O boundary for local visual OCR."""

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.config import get_settings
from app.content.media_analysis_artifacts import (
    MediaAnalysisIdentityConflictError,
    MediaAnalysisSourceChangedError,
    MediaAnalysisValidationError,
    PersistLevelOneMediaAnalyses,
    VisualOcrAnalysisInput,
)
from app.content.media_measurements import VideoMeasurementPermanentError
from app.content.visual_ocr import (
    FRAME_SAMPLING_VERSION,
    OCR_CONFIG_VERSION,
    OCR_RUNTIME_ID,
    OCR_VERSION,
    ObserveStoredVideoText,
    VisualOcrPermanentError,
    VisualOcrResultV1,
)
from app.infrastructure.object_storage import S3ObjectStorage
from app.infrastructure.persistence.media_analysis_uow import SqlAlchemyMediaAnalysisUnitOfWork
from app.infrastructure.persistence.media_measurement_assets import (
    SqlAlchemyMediaMeasurementAssetInspector,
)
from app.infrastructure.studio_resource import local_media_resource
from app.infrastructure.video_probe import FfprobeVideoProbe
from app.infrastructure.visual_ocr import (
    FfmpegPngFrameExtractor,
    FfprobeFrameSamplingProbe,
    TesseractOpticalTextRecognizer,
)
from app.workflows.media_measurement_activities import media_measurement_error_type
from app.workflows.visual_ocr import (
    OBSERVE_STORED_VIDEO_TEXT_ACTIVITY,
    VisualOcrWorkflowInput,
)


class VisualOcrActivities:
    def __init__(
        self,
        service: ObserveStoredVideoText | None = None,
        writer: PersistLevelOneMediaAnalyses | None = None,
    ) -> None:
        self._service = service
        self._writer = writer or PersistLevelOneMediaAnalyses(SqlAlchemyMediaAnalysisUnitOfWork())

    def _build_service(self, sampling_version: int) -> ObserveStoredVideoText:
        settings = get_settings()
        return ObserveStoredVideoText(
            SqlAlchemyMediaMeasurementAssetInspector(),
            S3ObjectStorage(
                endpoint_url=settings.s3_endpoint_url,
                access_key=settings.s3_access_key,
                secret_key=settings.s3_secret_key,
                bucket=settings.s3_bucket,
            ),
            FfprobeVideoProbe(),
            FfmpegPngFrameExtractor(),
            TesseractOpticalTextRecognizer(),
            max_bytes=settings.media_download_max_bytes,
            sampling_probe=FfprobeFrameSamplingProbe() if sampling_version == 2 else None,
        )

    @activity.defn(name=OBSERVE_STORED_VIDEO_TEXT_ACTIVITY)
    @local_media_resource
    async def observe_stored_video_text(self, data: VisualOcrWorkflowInput) -> VisualOcrResultV1:
        if (
            data.frame_sampling_version not in {1, FRAME_SAMPLING_VERSION}
            or data.ocr_version != OCR_VERSION
            or data.ocr_runtime_id != OCR_RUNTIME_ID
            or data.ocr_config_version != OCR_CONFIG_VERSION
        ):
            raise ApplicationError(
                "Visual OCR algorithm identity is unsupported",
                type="VisualOcrConfigurationError",
                non_retryable=True,
            )
        try:
            service = self._service or self._build_service(data.frame_sampling_version)
            result = await service.execute(data.asset_id)
        except VideoMeasurementPermanentError as error:
            raise ApplicationError(
                "Stored video OCR cannot be completed",
                type=media_measurement_error_type(error),
                non_retryable=True,
            ) from error
        except VisualOcrPermanentError as error:
            raise ApplicationError(
                "Stored video OCR cannot be completed",
                type=type(error).__name__,
                non_retryable=True,
            ) from error
        try:
            await self._writer.ocr(
                VisualOcrAnalysisInput(
                    source_revision=data.source_revision if data.generation else None,
                    source_sha256=(data.source_sha256 if data.generation else result.source_sha256)
                    or "",
                    result=result,
                )
            )
        except (
            MediaAnalysisSourceChangedError,
            MediaAnalysisIdentityConflictError,
            MediaAnalysisValidationError,
        ) as error:
            raise ApplicationError(
                "OCR artifact cannot be persisted", type=type(error).__name__, non_retryable=True
            ) from error
        return result
