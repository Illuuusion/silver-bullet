"""One retryable acquisition for a canonical provider reference revision."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from temporalio import workflow
from temporalio.common import RetryPolicy

from app.workflows.analysis_status import analysis_execution, attempt_workflow_id

ACQUIRE_MEDIA_ACTIVITY = "acquire_content_media_asset"


@dataclass(frozen=True, kw_only=True)
class MediaAcquisitionWorkflowInput:
    generation: int = 0
    asset_id: UUID
    source_revision: int
    source_sha256: str | None = None


def media_acquisition_workflow_id(data: MediaAcquisitionWorkflowInput) -> str:
    return attempt_workflow_id(
        f"media-acquisition:{data.asset_id}:r{data.source_revision}", data.generation
    )


@workflow.defn
class MediaAcquisitionWorkflow:
    @workflow.run
    async def run(self, data: MediaAcquisitionWorkflowInput) -> UUID:
        async with analysis_execution(
            data.asset_id,
            "acquisition",
            data.source_revision,
            generation=data.generation,
            source_sha256=data.source_sha256,
        ):
            return await workflow.execute_activity(
                ACQUIRE_MEDIA_ACTIVITY,
                data,
                start_to_close_timeout=timedelta(minutes=5),
                schedule_to_close_timeout=timedelta(minutes=16),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=1),
                    backoff_coefficient=2,
                    maximum_interval=timedelta(seconds=30),
                    maximum_attempts=3,
                    non_retryable_error_types=[
                        "ContentMediaAcquisitionNotFoundError",
                        "StaleMediaReferenceError",
                        "UnsafeMediaUrlError",
                        "MediaDownloadPermanentError",
                    ],
                ),
                result_type=UUID,
            )
