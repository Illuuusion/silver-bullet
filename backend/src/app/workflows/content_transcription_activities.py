"""Side-effect boundary for canonical stored-media transcription."""

from pathlib import Path

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.config import get_settings
from app.content.media_analysis_artifacts import MediaAnalysisSourceChangedError
from app.content.media_measurements import StoredObjectMaterializer, VideoMeasurementPermanentError
from app.content.speech_transcription import (
    CONFIG_VERSION,
    MODEL_ID,
    STT_VERSION,
    SpeechTranscriptionPermanentError,
    TranscribeStoredMedia,
)
from app.content.transcripts import (
    ContentTranscriptValidationError,
    GeneratedTranscriptConflictError,
    RegisterGeneratedTranscript,
)
from app.infrastructure.object_storage import S3ObjectStorage
from app.infrastructure.persistence.content_transcript_uow import (
    SqlAlchemyContentTranscriptUnitOfWork,
)
from app.infrastructure.persistence.content_transcripts import (
    SqlAlchemyContentTranscriptReadRepository,
)
from app.infrastructure.persistence.media_measurement_assets import (
    SqlAlchemyMediaMeasurementAssetInspector,
)
from app.infrastructure.studio_resource import local_media_resource
from app.infrastructure.whisper_cpp import (
    FfmpegAudioExtractor,
    SpeechTimingContractError,
    StoredMediaAudioInspector,
    WhisperCppTranscriber,
)
from app.workflows.content_transcription import (
    TRANSCRIBE_STORED_CONTENT_ACTIVITY,
    ContentTranscriptionWorkflowInput,
    ContentTranscriptionWorkflowResult,
)


class ContentTranscriptionActivities:
    def __init__(
        self,
        service: TranscribeStoredMedia | None = None,
        *,
        materializer: StoredObjectMaterializer | None = None,
    ) -> None:
        if service is None:
            settings = get_settings()
            if (
                settings.stt_model_path is None
                or settings.stt_model_id != MODEL_ID
                or settings.stt_config_version != CONFIG_VERSION
            ):
                raise ValueError("STT model path and supported identity must be configured")
            service = TranscribeStoredMedia(
                SqlAlchemyMediaMeasurementAssetInspector(),
                SqlAlchemyContentTranscriptReadRepository(),
                materializer
                or S3ObjectStorage(
                    endpoint_url=settings.s3_endpoint_url,
                    access_key=settings.s3_access_key,
                    secret_key=settings.s3_secret_key,
                    bucket=settings.s3_bucket,
                ),
                StoredMediaAudioInspector(),
                FfmpegAudioExtractor(timeout_seconds=settings.stt_extraction_timeout_seconds),
                WhisperCppTranscriber(
                    settings.stt_executable,
                    Path(settings.stt_model_path),
                    timeout_seconds=settings.stt_inference_timeout_seconds,
                ),
                RegisterGeneratedTranscript(SqlAlchemyContentTranscriptUnitOfWork()),
                max_bytes=settings.media_download_max_bytes,
            )
        self._service = service

    @activity.defn(name=TRANSCRIBE_STORED_CONTENT_ACTIVITY)
    @local_media_resource
    async def transcribe_stored_content(
        self, data: ContentTranscriptionWorkflowInput
    ) -> ContentTranscriptionWorkflowResult:
        if (
            data.stt_version != STT_VERSION
            or data.model_id != MODEL_ID
            or data.config_version != CONFIG_VERSION
        ):
            raise ApplicationError(
                "unsupported STT identity",
                type="SpeechTranscriptionPermanentError",
                non_retryable=True,
            )
        try:
            if data.generation:
                outcome = await self._service.execute(
                    data.asset_id,
                    source_revision=data.source_revision,
                    source_sha256=data.source_sha256,
                )
            else:
                outcome = await self._service.execute(data.asset_id)
        except (
            MediaAnalysisSourceChangedError,
            SpeechTranscriptionPermanentError,
            VideoMeasurementPermanentError,
            ContentTranscriptValidationError,
            GeneratedTranscriptConflictError,
        ) as error:
            details = (
                [error.safe_diagnostics()] if isinstance(error, SpeechTimingContractError) else []
            )
            raise ApplicationError(
                "stored-media transcription cannot be completed",
                *details,
                type=type(error).__name__,
                non_retryable=True,
            ) from error
        return ContentTranscriptionWorkflowResult(
            status=outcome.status,
            asset_id=outcome.asset_id,
            transcript_id=outcome.transcript_id,
            stt_version=data.stt_version,
            model_id=data.model_id,
            config_version=data.config_version,
            language=outcome.language,
            segment_count=outcome.segment_count,
        )
