"""Deterministic orchestration for versioned stored-media inspection."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from temporalio import workflow
from temporalio.common import RetryPolicy

from app.content.media_measurements import VideoCutMeasurementV1, VideoTechnicalMeasurementV1
from app.workflows.analysis_status import analysis_execution, attempt_workflow_id

MEASURE_STORED_VIDEO_TECHNICAL_ACTIVITY = "measure_stored_video_technical"
CURRENT_MEDIA_MEASUREMENT_VERSION = 3


@dataclass(frozen=True, kw_only=True)
class MediaMeasurementWorkflowInput:
    generation: int = 0
    source_revision: int | None = None
    source_sha256: str | None = None
    content_media_asset_id: UUID
    measurement_version: int = CURRENT_MEDIA_MEASUREMENT_VERSION

    def __post_init__(self) -> None:
        if self.measurement_version < 1:
            raise ValueError("measurement_version must be positive")


@dataclass(frozen=True, kw_only=True)
class MediaMeasurementWorkflowResult:
    asset_id: UUID
    content_item_id: UUID
    measurement_version: int
    technical_measurement: VideoTechnicalMeasurementV1
    cut_measurement: VideoCutMeasurementV1


def media_measurement_workflow_id(data: MediaMeasurementWorkflowInput) -> str:
    return attempt_workflow_id(
        f"media-measurement:{data.content_media_asset_id}:v{data.measurement_version}",
        data.generation,
    )


@workflow.defn
class MediaMeasurementWorkflow:
    """Delegate all persistence and media concerns to one retry-bounded Activity."""

    @workflow.run
    async def run(self, data: MediaMeasurementWorkflowInput) -> MediaMeasurementWorkflowResult:
        if data.measurement_version < 1:
            raise ValueError("measurement_version must be positive")
        async with analysis_execution(
            data.content_media_asset_id,
            "video",
            data.source_revision,
            generation=data.generation,
            source_sha256=data.source_sha256,
        ):
            return await workflow.execute_activity(
                MEASURE_STORED_VIDEO_TECHNICAL_ACTIVITY,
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
                        "MediaMeasurementInvalidInputError",
                        "MediaMeasurementWrongMediaKindError",
                        "MediaMeasurementIntegrityError",
                        "MediaMeasurementCorruptMediaError",
                        "MediaMeasurementUnsupportedMeasurementVersionError",
                    ],
                ),
                result_type=MediaMeasurementWorkflowResult,
            )


__all__ = [
    "CURRENT_MEDIA_MEASUREMENT_VERSION",
    "MEASURE_STORED_VIDEO_TECHNICAL_ACTIVITY",
    "MediaMeasurementWorkflow",
    "MediaMeasurementWorkflowInput",
    "MediaMeasurementWorkflowResult",
    "media_measurement_workflow_id",
]
