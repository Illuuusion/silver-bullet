import asyncio
from datetime import UTC, datetime
from os import environ
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from temporalio import activity
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

from app.content.media_measurements import (
    MaterializedStoredObject,
    MeasureStoredVideoTechnicalMetadata,
    VideoCutMeasurementV1,
    VideoTechnicalMeasurementV1,
)
from app.content.models import (
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
)
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.media_measurement_assets import (
    SqlAlchemyMediaMeasurementAssetInspector,
)
from app.infrastructure.temporal import (
    MediaMeasurementLaunchStatus,
    TemporalMediaMeasurementLauncher,
)
from app.social.models import SocialAccount, SocialPlatform
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.content_page_sync import CONTENT_INGESTION_TASK_QUEUE
from app.workflows.media_measurement import (
    MEASURE_STORED_VIDEO_TECHNICAL_ACTIVITY,
    MediaMeasurementWorkflow,
    MediaMeasurementWorkflowInput,
    MediaMeasurementWorkflowResult,
)
from app.workflows.media_measurement_activities import MeasureStoredVideoTechnicalActivities


def _require_temporal() -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("set RUN_TEMPORAL_INTEGRATION=1")


def _require_temporal_postgres() -> None:
    _require_temporal()
    if environ.get("RUN_VIDEO_MEASUREMENT_INTEGRATION") != "1":
        pytest.skip("set RUN_VIDEO_MEASUREMENT_INTEGRATION=1 for PostgreSQL")


class CurrentContractActivity:
    def __init__(self) -> None:
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.block = False
        self.fail_once = False

    @activity.defn(name=MEASURE_STORED_VIDEO_TECHNICAL_ACTIVITY)
    async def measure(self, data: MediaMeasurementWorkflowInput) -> MediaMeasurementWorkflowResult:
        self.calls += 1
        self.started.set()
        if self.block:
            await self.release.wait()
        if self.fail_once:
            self.fail_once = False
            raise ApplicationError(
                "invalid media", type="MediaMeasurementCorruptMediaError", non_retryable=True
            )
        return MediaMeasurementWorkflowResult(
            asset_id=data.content_media_asset_id,
            content_item_id=uuid4(),
            measurement_version=data.measurement_version,
            technical_measurement=VideoTechnicalMeasurementV1(
                schema_version=1,
                asset_id=data.content_media_asset_id,
                duration_seconds="1.000",
                width=320,
                height=240,
                frame_rate="25/1",
                has_video_stream=True,
                has_audio_stream=False,
            ),
            cut_measurement=VideoCutMeasurementV1(
                schema_version=1,
                asset_id=data.content_media_asset_id,
                cut_count=0,
                cuts_per_minute="0",
            ),
        )


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_current_contract_launcher_reuse_and_version_semantics() -> None:
    _require_temporal()
    client = await Client.connect("localhost:7233", namespace="default")
    queue = f"{CONTENT_INGESTION_TASK_QUEUE}-measurement-semantics-{uuid4()}"
    activities = CurrentContractActivity()
    async with Worker(
        client,
        task_queue=queue,
        workflows=[MediaMeasurementWorkflow],
        activities=[AnalysisStatusActivities().record_analysis_execution, activities.measure],
    ):
        launcher = TemporalMediaMeasurementLauncher(client, task_queue=queue)
        asset_id = uuid4()
        active = MediaMeasurementWorkflowInput(
            content_media_asset_id=asset_id, measurement_version=1
        )
        activities.block = True
        first = await launcher.start(active)
        await asyncio.wait_for(activities.started.wait(), timeout=10)
        assert (await launcher.start(active)).status == MediaMeasurementLaunchStatus.ALREADY_RUNNING
        assert activities.calls == 1
        activities.block = False
        activities.release.set()
        await client.get_workflow_handle(first.workflow_id).result()
        assert (
            await launcher.start(active)
        ).status == MediaMeasurementLaunchStatus.ALREADY_COMPLETED
        assert activities.calls == 1

        failed = MediaMeasurementWorkflowInput(
            content_media_asset_id=uuid4(), measurement_version=2
        )
        activities.fail_once = True
        started = await launcher.start(failed)
        first_run = (await client.get_workflow_handle(started.workflow_id).describe()).run_id
        with pytest.raises(WorkflowFailureError):
            await client.get_workflow_handle(started.workflow_id).result()
        rerun = await launcher.start(failed)
        second_run = (await client.get_workflow_handle(rerun.workflow_id).describe()).run_id
        assert rerun.status == MediaMeasurementLaunchStatus.STARTED
        assert rerun.workflow_id == started.workflow_id and first_run != second_run
        await client.get_workflow_handle(rerun.workflow_id).result()

        for version, closure in ((4, "cancel"), (5, "terminate")):
            activities.block = True
            activities.started = asyncio.Event()
            activities.release = asyncio.Event()
            data = MediaMeasurementWorkflowInput(
                content_media_asset_id=uuid4(), measurement_version=version
            )
            initial = await launcher.start(data)
            await asyncio.wait_for(activities.started.wait(), timeout=10)
            initial_run = (await client.get_workflow_handle(initial.workflow_id).describe()).run_id
            handle = client.get_workflow_handle(initial.workflow_id)
            if closure == "cancel":
                await handle.cancel()
                expected = WorkflowExecutionStatus.CANCELED
            else:
                await handle.terminate("test termination")
                expected = WorkflowExecutionStatus.TERMINATED
            with pytest.raises(WorkflowFailureError):
                await handle.result()
            assert (
                await client.get_workflow_handle(initial.workflow_id, run_id=initial_run).describe()
            ).status == expected
            activities.block = False
            activities.release.set()
            replacement = await launcher.start(data)
            replacement_run = (
                await client.get_workflow_handle(replacement.workflow_id).describe()
            ).run_id
            assert replacement.status == MediaMeasurementLaunchStatus.STARTED
            assert replacement.workflow_id == initial.workflow_id and replacement_run != initial_run
            await client.get_workflow_handle(replacement.workflow_id).result()

        version_two = MediaMeasurementWorkflowInput(
            content_media_asset_id=asset_id, measurement_version=3
        )
        assert (await launcher.start(version_two)).workflow_id != first.workflow_id


class _StorageThatMustNotRun:
    def __init__(self) -> None:
        self.calls = 0

    async def download_to_file(
        self, storage_key: str, destination: Path, *, max_bytes: int
    ) -> MaterializedStoredObject:
        _ = storage_key, destination, max_bytes
        self.calls += 1
        raise AssertionError("object storage must not be read before asset validation")


class _ProbeThatMustNotRun:
    def __init__(self) -> None:
        self.calls = 0

    async def inspect(self, local_path: Path, *, asset_id: UUID) -> VideoTechnicalMeasurementV1:
        _ = local_path, asset_id
        self.calls += 1
        raise AssertionError("ffprobe must not run before asset validation")


class _CutDetectorThatMustNotRun:
    async def detect(
        self,
        local_path: Path,
        *,
        asset_id: UUID,
        duration_seconds: str | None,
        has_video_stream: bool,
    ) -> VideoCutMeasurementV1:
        _ = local_path, asset_id, duration_seconds, has_video_stream
        raise AssertionError("cut detection must not run before asset validation")


class _CountingProductionActivities:
    def __init__(self, service: MeasureStoredVideoTechnicalMetadata) -> None:
        self.calls = 0
        self._delegate = MeasureStoredVideoTechnicalActivities(service)

    @activity.defn(name=MEASURE_STORED_VIDEO_TECHNICAL_ACTIVITY)
    async def measure(self, data: MediaMeasurementWorkflowInput) -> MediaMeasurementWorkflowResult:
        self.calls += 1
        return await self._delegate.measure_stored_video_technical(data)


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_real_temporal_missing_asset_is_non_retryable_without_storage_or_probe() -> None:
    _require_temporal_postgres()
    missing_asset_id = uuid4()
    activities, storage, probe = _production_activities_with_forbidden_boundaries()
    caught = await _run_failing_production_measurement(missing_asset_id, activities)
    error = _application_error(caught)
    assert error.type == "MediaMeasurementAssetNotFoundError"
    assert error.non_retryable
    assert activities.calls == 1
    assert storage.calls == 0
    assert probe.calls == 0


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_real_temporal_referenced_asset_is_non_retryable_without_storage_or_probe() -> None:
    _require_temporal_postgres()
    creator_id, account_id, content_id, asset_id = uuid4(), uuid4(), uuid4(), uuid4()
    try:
        await engine.dispose()
        await _persist_referenced_video_asset(creator_id, account_id, content_id, asset_id)
        async with SessionLocal() as session:
            persisted = await session.get(ContentMediaAsset, asset_id)
        assert persisted is not None
        assert persisted.acquisition_state == ContentMediaAcquisitionState.REFERENCED
        activities, storage, probe = _production_activities_with_forbidden_boundaries()
        caught = await _run_failing_production_measurement(asset_id, activities)
        error = _application_error(caught)
        assert error.type == "MediaMeasurementAssetNotStoredError"
        assert error.non_retryable
        assert activities.calls == 1
        assert storage.calls == 0
        assert probe.calls == 0
    finally:
        async with SessionLocal() as session:
            creator = await session.get(Creator, creator_id)
            if creator is not None:
                await session.delete(creator)
            await session.commit()
        await engine.dispose()


def _production_activities_with_forbidden_boundaries() -> tuple[
    _CountingProductionActivities, _StorageThatMustNotRun, _ProbeThatMustNotRun
]:
    storage = _StorageThatMustNotRun()
    probe = _ProbeThatMustNotRun()
    service = MeasureStoredVideoTechnicalMetadata(
        SqlAlchemyMediaMeasurementAssetInspector(),
        storage,
        probe,
        _CutDetectorThatMustNotRun(),
        max_bytes=1024,
    )
    return _CountingProductionActivities(service), storage, probe


async def _run_failing_production_measurement(
    asset_id: UUID, activities: _CountingProductionActivities
) -> WorkflowFailureError:
    await engine.dispose()
    client = await Client.connect("localhost:7233", namespace="default")
    queue = f"{CONTENT_INGESTION_TASK_QUEUE}-measurement-validation-{uuid4()}"
    workflow_id = f"measurement-validation-{uuid4()}"
    async with Worker(
        client,
        task_queue=queue,
        workflows=[MediaMeasurementWorkflow],
        activities=[AnalysisStatusActivities().record_analysis_execution, activities.measure],
    ):
        with pytest.raises(WorkflowFailureError) as caught:
            await client.execute_workflow(
                MediaMeasurementWorkflow.__name__,
                MediaMeasurementWorkflowInput(content_media_asset_id=asset_id),
                id=workflow_id,
                task_queue=queue,
            )
    description = await client.get_workflow_handle(workflow_id).describe()
    assert description.status == WorkflowExecutionStatus.FAILED
    return caught.value


def _application_error(error: BaseException) -> ApplicationError:
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, ApplicationError):
            return current
        current = current.__cause__
    raise AssertionError("workflow failure did not retain its ApplicationError")


async def _persist_referenced_video_asset(
    creator_id: UUID, account_id: UUID, content_id: UUID, asset_id: UUID
) -> None:
    async with SessionLocal() as session:
        now = datetime.now(UTC)
        session.add(Creator(id=creator_id, display_name="measurement validation"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        session.add(
            ContentItem(
                id=content_id,
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(content_id),
                kind=ContentKind.SHORT_VIDEO,
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        session.add(
            ContentMediaAsset(
                id=asset_id,
                content_item_id=content_id,
                source_url="https://example.test/referenced-video.mp4",
                acquisition_state=ContentMediaAcquisitionState.REFERENCED,
                media_kind=ContentMediaKind.VIDEO,
            )
        )
        await session.commit()
