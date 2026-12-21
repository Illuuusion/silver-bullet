"""Deterministic visual OCR workflow for one canonical media asset."""

from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

from temporalio import workflow
from temporalio.common import RetryPolicy

from app.content.visual_ocr import (
    FRAME_SAMPLING_VERSION,
    OCR_CONFIG_VERSION,
    OCR_RUNTIME_ID,
    OCR_VERSION,
    VisualOcrResultV1,
)
from app.workflows.analysis_status import analysis_execution, attempt_workflow_id

CONTENT_VISION_TASK_QUEUE = "content-vision"
OBSERVE_STORED_VIDEO_TEXT_ACTIVITY = "observe_stored_video_text"


@dataclass(frozen=True, kw_only=True)
class VisualOcrWorkflowInput:
    generation: int = 0
    source_revision: int | None = None
    source_sha256: str | None = None
    asset_id: UUID
    frame_sampling_version: int = FRAME_SAMPLING_VERSION
    ocr_version: int = OCR_VERSION
    ocr_runtime_id: str = OCR_RUNTIME_ID
    ocr_config_version: str = OCR_CONFIG_VERSION


def visual_ocr_workflow_id(data: VisualOcrWorkflowInput) -> str:
    digest = sha256(f"{data.ocr_runtime_id}\0{data.ocr_config_version}".encode()).hexdigest()[:24]
    return attempt_workflow_id(
        f"visual-ocr:{data.asset_id}:f{data.frame_sampling_version}:o{data.ocr_version}:{digest}",
        data.generation,
    )


@workflow.defn
class VisualOcrWorkflow:
    @workflow.run
    async def run(self, data: VisualOcrWorkflowInput) -> VisualOcrResultV1:
        async with analysis_execution(
            data.asset_id,
            "ocr",
            data.source_revision,
            generation=data.generation,
            source_sha256=data.source_sha256,
        ):
            return await workflow.execute_activity(
                OBSERVE_STORED_VIDEO_TEXT_ACTIVITY,
                data,
                start_to_close_timeout=timedelta(minutes=15),
                schedule_to_close_timeout=timedelta(minutes=45),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=1),
                    backoff_coefficient=2,
                    maximum_interval=timedelta(seconds=10),
                    maximum_attempts=3,
                    non_retryable_error_types=[
                        "VisualOcrConfigurationError",
                        "VisualOcrOutputError",
                        "MediaMeasurementAssetNotFoundError",
                        "MediaMeasurementAssetNotStoredError",
                        "MediaMeasurementWrongMediaKindError",
                        "MediaMeasurementIntegrityError",
                        "MediaMeasurementCorruptMediaError",
                    ],
                ),
                result_type=VisualOcrResultV1,
            )
