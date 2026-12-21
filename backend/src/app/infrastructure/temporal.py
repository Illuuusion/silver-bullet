from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Any, cast

from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from app.config import get_settings
from app.workflows.audio_measurement import (
    AudioMeasurementWorkflow,
    AudioMeasurementWorkflowInput,
    audio_measurement_workflow_id,
)
from app.workflows.content_metrics_sync import (
    SyncSocialAccountContentMetricsWorkflow,
    SyncSocialAccountContentMetricsWorkflowInput,
    content_metrics_sync_workflow_id,
)
from app.workflows.content_page_sync import (
    CONTENT_INGESTION_TASK_QUEUE,
    SyncSocialAccountContentPageWorkflow,
    SyncSocialAccountContentPageWorkflowInput,
    content_page_sync_workflow_id,
)
from app.workflows.content_transcription import (
    CONTENT_TRANSCRIPTION_TASK_QUEUE,
    ContentTranscriptionWorkflow,
    ContentTranscriptionWorkflowInput,
    content_transcription_workflow_id,
)
from app.workflows.incremental_content_sync import (
    IncrementalSocialAccountContentSyncWorkflow,
    IncrementalSocialAccountContentSyncWorkflowInput,
    incremental_content_sync_workflow_id,
)
from app.workflows.initial_content_sync import (
    InitialSocialAccountContentSyncWorkflow,
    InitialSocialAccountContentSyncWorkflowInput,
    initial_content_sync_workflow_id,
)
from app.workflows.media_acquisition import (
    MediaAcquisitionWorkflow,
    MediaAcquisitionWorkflowInput,
    media_acquisition_workflow_id,
)
from app.workflows.media_measurement import (
    MediaMeasurementWorkflow,
    MediaMeasurementWorkflowInput,
    media_measurement_workflow_id,
)
from app.workflows.metric_horizon_collection import (
    MetricHorizonCollectionWorkflow,
    MetricHorizonCollectionWorkflowInput,
    metric_horizon_collection_workflow_id,
)
from app.workflows.recent_import import RecentContentImportWorkflow, RecentImportInput
from app.workflows.visual_ocr import (
    CONTENT_VISION_TASK_QUEUE,
    VisualOcrWorkflow,
    VisualOcrWorkflowInput,
    visual_ocr_workflow_id,
)


class TemporalRecentImportLauncher:
    def __init__(self, client: Client, task_queue: str = CONTENT_INGESTION_TASK_QUEUE) -> None:
        self._client = client
        self._task_queue = task_queue

    async def start(self, data: RecentImportInput) -> object:
        return await _start_media_workflow(
            self._client,
            RecentContentImportWorkflow.run,
            data,
            f"recent-import:{data.import_id}",
            self._task_queue,
        )


class TemporalMetricHorizonLauncher:
    def __init__(self, client: Client, task_queue: str = CONTENT_INGESTION_TASK_QUEUE) -> None:
        self._client = client
        self._task_queue = task_queue

    async def start(self, data: MetricHorizonCollectionWorkflowInput) -> object:
        try:
            return await self._client.start_workflow(
                MetricHorizonCollectionWorkflow.run,
                data,
                id=metric_horizon_collection_workflow_id(data),
                task_queue=self._task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            )
        except WorkflowAlreadyStartedError:
            return None


class MediaMeasurementLaunchStatus(StrEnum):
    STARTED = "started"
    ALREADY_RUNNING = "already_running"
    ALREADY_COMPLETED = "already_completed"
    ALREADY_FINISHED = "already_finished"


@dataclass(frozen=True, kw_only=True)
class MediaMeasurementWorkflowStartResult:
    workflow_id: str
    status: MediaMeasurementLaunchStatus


class ContentTranscriptionLaunchStatus(StrEnum):
    STARTED = "started"
    ALREADY_RUNNING = "already_running"
    ALREADY_COMPLETED = "already_completed"
    ALREADY_FINISHED = "already_finished"


@dataclass(frozen=True, kw_only=True)
class ContentTranscriptionWorkflowStartResult:
    workflow_id: str
    status: ContentTranscriptionLaunchStatus


@dataclass(frozen=True, kw_only=True)
class VisualOcrWorkflowStartResult:
    workflow_id: str
    status: ContentTranscriptionLaunchStatus


class MediaWorkflowLaunchStatus(StrEnum):
    STARTED = "started"
    ALREADY_RUNNING = "already_running"
    ALREADY_COMPLETED = "already_completed"
    ALREADY_FINISHED = "already_finished"


@dataclass(frozen=True, kw_only=True)
class MediaWorkflowStartResult:
    workflow_id: str
    status: MediaWorkflowLaunchStatus


async def _start_media_workflow(
    client: Client,
    workflow_run: object,
    data: object,
    workflow_id: str,
    task_queue: str,
    *,
    execution_timeout: timedelta | None = None,
) -> MediaWorkflowStartResult:
    try:
        await client.start_workflow(
            cast(Any, workflow_run),
            cast(Any, data),
            id=workflow_id,
            task_queue=task_queue,
            id_reuse_policy=(
                WorkflowIDReusePolicy.REJECT_DUPLICATE
                if getattr(data, "generation", 0)
                else WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY
            ),
            id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            execution_timeout=execution_timeout,
        )
    except WorkflowAlreadyStartedError as error:
        description = await client.get_workflow_handle(workflow_id, run_id=error.run_id).describe()
        if description.status == WorkflowExecutionStatus.RUNNING:
            status = MediaWorkflowLaunchStatus.ALREADY_RUNNING
        elif description.status == WorkflowExecutionStatus.COMPLETED:
            status = MediaWorkflowLaunchStatus.ALREADY_COMPLETED
        elif getattr(data, "generation", 0):
            status = MediaWorkflowLaunchStatus.ALREADY_FINISHED
        else:
            raise RuntimeError("Temporal rejected unsuccessful media workflow reuse") from error
        return MediaWorkflowStartResult(workflow_id=workflow_id, status=status)
    return MediaWorkflowStartResult(
        workflow_id=workflow_id, status=MediaWorkflowLaunchStatus.STARTED
    )


class TemporalMediaAcquisitionLauncher:
    def __init__(self, client: Client, task_queue: str = CONTENT_INGESTION_TASK_QUEUE) -> None:
        self._client = client
        self._task_queue = task_queue

    async def start(self, data: MediaAcquisitionWorkflowInput) -> MediaWorkflowStartResult:
        return await _start_media_workflow(
            self._client,
            MediaAcquisitionWorkflow.run,
            data,
            media_acquisition_workflow_id(data),
            self._task_queue,
            execution_timeout=timedelta(minutes=17),
        )


class TemporalAudioMeasurementLauncher:
    def __init__(self, client: Client, task_queue: str = CONTENT_INGESTION_TASK_QUEUE) -> None:
        self._client = client
        self._task_queue = task_queue

    async def start(self, data: AudioMeasurementWorkflowInput) -> MediaWorkflowStartResult:
        return await _start_media_workflow(
            self._client,
            AudioMeasurementWorkflow.run,
            data,
            audio_measurement_workflow_id(data),
            self._task_queue,
        )


async def get_temporal_client() -> Client:
    from app.infrastructure.read_only import require_execution

    require_execution()
    """Create a Temporal client; worker registration remains in the worker process."""
    settings = get_settings()
    return await Client.connect(settings.temporal_target, namespace=settings.temporal_namespace)


class TemporalMediaMeasurementLauncher:
    """Start one versioned measurement execution without reopening a completed identity."""

    def __init__(self, client: Client, task_queue: str = CONTENT_INGESTION_TASK_QUEUE) -> None:
        self._client = client
        self._task_queue = task_queue

    async def start(
        self, data: MediaMeasurementWorkflowInput
    ) -> MediaMeasurementWorkflowStartResult:
        workflow_id = media_measurement_workflow_id(data)
        try:
            await self._client.start_workflow(
                MediaMeasurementWorkflow.run,
                data,
                id=workflow_id,
                task_queue=self._task_queue,
                id_reuse_policy=(
                    WorkflowIDReusePolicy.REJECT_DUPLICATE
                    if getattr(data, "generation", 0)
                    else WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY
                ),
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            )
        except WorkflowAlreadyStartedError as error:
            description = await self._client.get_workflow_handle(
                workflow_id, run_id=error.run_id
            ).describe()
            if description.status == WorkflowExecutionStatus.RUNNING:
                status = MediaMeasurementLaunchStatus.ALREADY_RUNNING
            elif description.status == WorkflowExecutionStatus.COMPLETED:
                status = MediaMeasurementLaunchStatus.ALREADY_COMPLETED
            elif data.generation:
                status = MediaMeasurementLaunchStatus.ALREADY_FINISHED
            else:
                raise RuntimeError(
                    "Temporal rejected reuse for an unsuccessful media measurement execution "
                    f"with status {description.status!s}"
                ) from error
            return MediaMeasurementWorkflowStartResult(workflow_id=workflow_id, status=status)
        return MediaMeasurementWorkflowStartResult(
            workflow_id=workflow_id, status=MediaMeasurementLaunchStatus.STARTED
        )


class TemporalContentTranscriptionLauncher:
    def __init__(self, client: Client, task_queue: str = CONTENT_TRANSCRIPTION_TASK_QUEUE) -> None:
        self._client = client
        self._task_queue = task_queue

    async def start(
        self, data: ContentTranscriptionWorkflowInput
    ) -> ContentTranscriptionWorkflowStartResult:
        workflow_id = content_transcription_workflow_id(data)
        try:
            await self._client.start_workflow(
                ContentTranscriptionWorkflow.run,
                data,
                id=workflow_id,
                task_queue=self._task_queue,
                # Lost outbox acknowledgement must not rerun deterministic model
                # failures. Recoverable failures use an explicit new generation.
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
                execution_timeout=timedelta(minutes=25),
            )
        except WorkflowAlreadyStartedError as error:
            description = await self._client.get_workflow_handle(
                workflow_id, run_id=error.run_id
            ).describe()
            if description.status == WorkflowExecutionStatus.RUNNING:
                status = ContentTranscriptionLaunchStatus.ALREADY_RUNNING
            elif description.status == WorkflowExecutionStatus.COMPLETED:
                status = ContentTranscriptionLaunchStatus.ALREADY_COMPLETED
            else:
                status = ContentTranscriptionLaunchStatus.ALREADY_FINISHED
            return ContentTranscriptionWorkflowStartResult(workflow_id=workflow_id, status=status)
        return ContentTranscriptionWorkflowStartResult(
            workflow_id=workflow_id, status=ContentTranscriptionLaunchStatus.STARTED
        )


class TemporalVisualOcrLauncher:
    def __init__(self, client: Client, task_queue: str = CONTENT_VISION_TASK_QUEUE) -> None:
        self._client = client
        self._task_queue = task_queue

    async def start(self, data: VisualOcrWorkflowInput) -> VisualOcrWorkflowStartResult:
        workflow_id = visual_ocr_workflow_id(data)
        try:
            await self._client.start_workflow(
                VisualOcrWorkflow.run,
                data,
                id=workflow_id,
                task_queue=self._task_queue,
                id_reuse_policy=(
                    WorkflowIDReusePolicy.REJECT_DUPLICATE
                    if getattr(data, "generation", 0)
                    else WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY
                ),
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
                execution_timeout=timedelta(minutes=46),
            )
        except WorkflowAlreadyStartedError as error:
            description = await self._client.get_workflow_handle(
                workflow_id, run_id=error.run_id
            ).describe()
            if description.status == WorkflowExecutionStatus.RUNNING:
                status = ContentTranscriptionLaunchStatus.ALREADY_RUNNING
            elif description.status == WorkflowExecutionStatus.COMPLETED:
                status = ContentTranscriptionLaunchStatus.ALREADY_COMPLETED
            elif data.generation:
                status = ContentTranscriptionLaunchStatus.ALREADY_FINISHED
            else:
                raise RuntimeError("Temporal rejected unsuccessful visual OCR reuse") from error
            return VisualOcrWorkflowStartResult(workflow_id=workflow_id, status=status)
        return VisualOcrWorkflowStartResult(
            workflow_id=workflow_id, status=ContentTranscriptionLaunchStatus.STARTED
        )


class TemporalCredentialUpgradeLauncher:
    def __init__(self, client: Client, task_queue: str = CONTENT_INGESTION_TASK_QUEUE) -> None:
        self._client = client
        self._task_queue = task_queue

    async def start(self, data: Any) -> str:
        from app.workflows.credential_upgrade import (
            CredentialUpgradeWorkflow,
            credential_upgrade_workflow_id,
        )

        workflow_id = credential_upgrade_workflow_id(data)
        try:
            await self._client.start_workflow(
                CredentialUpgradeWorkflow.run,
                data,
                id=workflow_id,
                task_queue=self._task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            )
        except WorkflowAlreadyStartedError:
            return workflow_id
        return workflow_id


class TemporalContentPageSyncLauncher:
    """Small infrastructure boundary for starting the bounded content page workflow."""

    def __init__(self, client: Client) -> None:
        self._client = client

    async def start(self, data: SyncSocialAccountContentPageWorkflowInput) -> str:
        workflow_id = content_page_sync_workflow_id(data)
        try:
            handle = await self._client.start_workflow(
                SyncSocialAccountContentPageWorkflow.run,
                data,
                id=workflow_id,
                task_queue=CONTENT_INGESTION_TASK_QUEUE,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
                execution_timeout=timedelta(minutes=10),
            )
        except WorkflowAlreadyStartedError:
            return workflow_id
        return handle.id


class TemporalInitialContentSyncLauncher:
    """Small infrastructure boundary for starting one bounded initial account sync."""

    def __init__(self, client: Client) -> None:
        self._client = client

    async def start(self, data: InitialSocialAccountContentSyncWorkflowInput) -> str:
        workflow_id = initial_content_sync_workflow_id(data)
        try:
            handle = await self._client.start_workflow(
                InitialSocialAccountContentSyncWorkflow.run,
                data,
                id=workflow_id,
                task_queue=CONTENT_INGESTION_TASK_QUEUE,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
                # Fifty sequential activities may each consume their five-minute schedule window.
                execution_timeout=timedelta(hours=5),
            )
        except WorkflowAlreadyStartedError:
            return workflow_id
        return handle.id


class TemporalIncrementalContentSyncLauncher:
    def __init__(self, client: Client) -> None:
        self._client = client

    async def start(self, data: IncrementalSocialAccountContentSyncWorkflowInput) -> str:
        workflow_id = incremental_content_sync_workflow_id(data)
        try:
            handle = await self._client.start_workflow(
                IncrementalSocialAccountContentSyncWorkflow.run,
                data,
                id=workflow_id,
                task_queue=CONTENT_INGESTION_TASK_QUEUE,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
                execution_timeout=timedelta(minutes=20),
            )
        except WorkflowAlreadyStartedError:
            return workflow_id
        return handle.id


class TemporalContentMetricsSyncLauncher:
    """Infrastructure boundary for one bounded account metrics batch."""

    def __init__(self, client: Client) -> None:
        self._client = client

    async def start(self, data: SyncSocialAccountContentMetricsWorkflowInput) -> str:
        workflow_id = content_metrics_sync_workflow_id(data)
        try:
            handle = await self._client.start_workflow(
                SyncSocialAccountContentMetricsWorkflow.run,
                data,
                id=workflow_id,
                task_queue=CONTENT_INGESTION_TASK_QUEUE,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
                execution_timeout=timedelta(minutes=30),
            )
        except WorkflowAlreadyStartedError:
            return workflow_id
        return handle.id


class TemporalCredentialRefreshLauncher:
    def __init__(self, client: Client, task_queue: str = CONTENT_INGESTION_TASK_QUEUE) -> None:
        self._client, self._task_queue = client, task_queue

    async def start(self, data: Any) -> str:
        from app.workflows.credential_refresh import (
            CredentialRefreshWorkflow,
            credential_refresh_workflow_id,
        )

        workflow_id = credential_refresh_workflow_id(data)
        try:
            await self._client.start_workflow(
                CredentialRefreshWorkflow.run,
                data,
                id=workflow_id,
                task_queue=self._task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            )
        except WorkflowAlreadyStartedError:
            return workflow_id
        return workflow_id
