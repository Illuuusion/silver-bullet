"""Versioned deterministic audio measurement workflow."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from temporalio import workflow
from temporalio.common import RetryPolicy

from app.content.audio_measurements import AudioTechnicalMeasurementV1
from app.workflows.analysis_status import analysis_execution, attempt_workflow_id

MEASURE_STORED_AUDIO_ACTIVITY = "measure_stored_audio_technical"
CURRENT_AUDIO_MEASUREMENT_VERSION = 1


@dataclass(frozen=True, kw_only=True)
class AudioMeasurementWorkflowInput:
    generation: int = 0
    source_revision: int | None = None
    source_sha256: str | None = None
    content_media_asset_id: UUID
    measurement_version: int = CURRENT_AUDIO_MEASUREMENT_VERSION


@dataclass(frozen=True, kw_only=True)
class AudioMeasurementWorkflowResult:
    asset_id: UUID
    content_item_id: UUID
    measurement_version: int
    audio_measurement: AudioTechnicalMeasurementV1


def audio_measurement_workflow_id(data: AudioMeasurementWorkflowInput) -> str:
    return attempt_workflow_id(
        f"audio-measurement:{data.content_media_asset_id}:v{data.measurement_version}",
        data.generation,
    )


@workflow.defn
class AudioMeasurementWorkflow:
    @workflow.run
    async def run(self, data: AudioMeasurementWorkflowInput) -> AudioMeasurementWorkflowResult:
        async with analysis_execution(
            data.content_media_asset_id,
            "audio",
            data.source_revision,
            generation=data.generation,
            source_sha256=data.source_sha256,
        ):
            return await workflow.execute_activity(
                MEASURE_STORED_AUDIO_ACTIVITY,
                data,
                start_to_close_timeout=timedelta(minutes=2),
                schedule_to_close_timeout=timedelta(minutes=6),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=1),
                    backoff_coefficient=2.0,
                    maximum_interval=timedelta(seconds=10),
                    maximum_attempts=3,
                    non_retryable_error_types=[
                        "MediaMeasurementAssetNotFoundError",
                        "MediaMeasurementAssetNotStoredError",
                        "MediaMeasurementWrongMediaKindError",
                        "MediaMeasurementIntegrityError",
                        "MediaMeasurementCorruptMediaError",
                        "AudioMeasurementUnsupportedVersionError",
                    ],
                ),
                result_type=AudioMeasurementWorkflowResult,
            )
