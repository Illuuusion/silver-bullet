"""Deterministic orchestration for one canonical STT identity."""

from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

from temporalio import workflow
from temporalio.common import RetryPolicy

from app.content.speech_transcription import CONFIG_VERSION, MODEL_ID, STT_VERSION
from app.workflows.analysis_status import analysis_execution, attempt_workflow_id

CONTENT_TRANSCRIPTION_TASK_QUEUE = "content-transcription"
TRANSCRIBE_STORED_CONTENT_ACTIVITY = "transcribe_stored_content"


@dataclass(frozen=True, kw_only=True)
class ContentTranscriptionWorkflowInput:
    generation: int = 0
    source_revision: int | None = None
    source_sha256: str | None = None
    asset_id: UUID
    stt_version: int = STT_VERSION
    model_id: str = MODEL_ID
    config_version: str = CONFIG_VERSION


@dataclass(frozen=True, kw_only=True)
class ContentTranscriptionWorkflowResult:
    status: str
    asset_id: UUID
    transcript_id: UUID | None
    stt_version: int
    model_id: str
    config_version: str
    language: str | None
    segment_count: int


def content_transcription_workflow_id(data: ContentTranscriptionWorkflowInput) -> str:
    identity = f"{data.model_id}\0{data.config_version}".encode()
    digest = sha256(identity).hexdigest()[:24]
    return attempt_workflow_id(
        f"content-transcription:{data.asset_id}:v{data.stt_version}:{digest}", data.generation
    )


@workflow.defn
class ContentTranscriptionWorkflow:
    @workflow.run
    async def run(
        self, data: ContentTranscriptionWorkflowInput
    ) -> ContentTranscriptionWorkflowResult:
        async with analysis_execution(
            data.asset_id,
            "transcript",
            data.source_revision,
            generation=data.generation,
            source_sha256=data.source_sha256,
        ):
            return await workflow.execute_activity(
                TRANSCRIBE_STORED_CONTENT_ACTIVITY,
                data,
                start_to_close_timeout=timedelta(minutes=8),
                schedule_to_close_timeout=timedelta(minutes=24),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=1),
                    backoff_coefficient=2,
                    maximum_interval=timedelta(seconds=10),
                    maximum_attempts=3,
                    non_retryable_error_types=[
                        "SpeechTranscriptionPermanentError",
                        "SpeechRuntimeConfigurationError",
                        "SpeechRuntimeOutputError",
                        "SpeechMediaDecodeError",
                        "VideoMeasurementIntegrityError",
                        "VideoMeasurementCorruptMediaError",
                        "ContentTranscriptValidationError",
                        "GeneratedTranscriptConflictError",
                    ],
                ),
                result_type=ContentTranscriptionWorkflowResult,
            )
