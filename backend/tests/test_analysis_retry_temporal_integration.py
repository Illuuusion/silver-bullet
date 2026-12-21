"""Real terminal Temporal runs, generation fencing and standard assembly convergence."""

import asyncio
from os import environ
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update
from temporalio.client import Client, WorkflowFailureError
from temporalio.worker import Worker

from analysis_reconciliation_workflow_fixture import UnobservedTerminalWorkflow
from app.content.models import ContentMediaAsset
from app.infrastructure.persistence.analysis_execution import AnalysisExecution
from app.infrastructure.persistence.analysis_reconciliation import AnalysisExecutionReconciler
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from retry_pipeline_fixture import recovery_workers
from test_analysis_reconciliation_integration import age
from test_analysis_reconciliation_temporal_integration import timed_out_execution
from test_analysis_retry_integration import failed_current, retry
from test_creator_workspace_integration import imported_context, reader
from test_creator_workspace_integration import mock_mode as mock_mode
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.temporal_integration, pytest.mark.asyncio]


@pytest.mark.parametrize("terminal", ["timeout", "canceled", "terminated"])
async def test_terminal_retry_new_attempt_duplicate_dispatch_and_automatic_assembly(
    isolated_migration_db: MigrationDatabase,
    terminal: str,
) -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires local Temporal")
    db = isolated_migration_db
    actor, account = await imported_context(db)
    async with db.sessions.begin() as session:
        asset = await session.scalar(select(ContentMediaAsset).limit(1))
        assert asset
        await session.execute(update(OutboxEvent).values(dispatched_at=func.clock_timestamp()))
    if terminal == "timeout":
        client = await timed_out_execution(db, asset.id)
    else:
        client = await Client.connect("localhost:7233")
        queue = f"stage16e-terminal-{uuid4()}"
        async with Worker(
            client,
            task_queue=queue,
            workflows=[UnobservedTerminalWorkflow],
            activities=[AnalysisStatusActivities(db.sessions).record_analysis_execution],
        ):
            handle = await client.start_workflow(
                UnobservedTerminalWorkflow.run,
                args=[asset.id, "terminated"],
                id=f"stage16e-old-{uuid4()}",
                task_queue=queue,
            )
            async with asyncio.timeout(20):
                while True:
                    async with db.sessions() as session:
                        if await session.scalar(select(AnalysisExecution.execution_key)):
                            break
                    await asyncio.sleep(0.05)
            if terminal == "canceled":
                await handle.cancel()
            else:
                await handle.terminate()
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(handle.result(), 20)
    await age(db)
    reconciler = AnalysisExecutionReconciler(client, db.sessions)
    assert await reconciler.reconcile() == 1
    item = next(
        i
        for i in (await reader(db).execute(actor)).content
        if i.content_id == asset.content_item_id
    )
    assert item.retry_available
    assert (await retry(db, actor, account, item)).outcome == "STARTED"
    async with recovery_workers(db, asset.id) as (dispatcher, entered, release, _):
        assert await dispatcher.dispatch_once()
        await asyncio.wait_for(entered.wait(), 20)
        assert (await reader(db).execute(actor)).analysis.running_count == 1
        # Lost dispatch acknowledgement/crash: restore only the delivery lease state.
        # Workflow generation identity prevents a second Temporal run.
        async with db.sessions.begin() as session:
            event = await session.scalar(
                select(OutboxEvent).where(
                    OutboxEvent.aggregate_id == asset.id,
                    OutboxEvent.payload["generation"].as_integer() == 1,
                )
            )
            assert event
            event.dispatched_at = None
        assert await dispatcher.dispatch_once()
        assert await reconciler.reconcile() == 0
        release.set()
        async with asyncio.timeout(30):
            while (await reader(db).execute(actor)).analysis.completed_count != 1:
                await dispatcher.dispatch_once()
                await asyncio.sleep(0.05)
    projection = await reader(db).execute(actor)
    assert projection.results.decision is None
    async with db.sessions() as session:
        rows = list(
            (
                await session.scalars(
                    select(AnalysisExecution).where(
                        AnalysisExecution.asset_id == asset.id,
                        AnalysisExecution.stage == "acquisition",
                    )
                )
            ).all()
        )
        assert len(rows) == 2
        assert {r.generation: r.state for r in rows} == {0: "failed", 1: "completed"}
        old = next(r for r in rows if r.generation == 0)
        assert old.failure_category == terminal


async def test_dispatched_retry_rotates_before_acquisition_commit(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from app.content.media_assets import RegisterContentMediaAssetInput
    from app.content.models import ContentRepresentation
    from app.infrastructure.persistence.content_media_assets import (
        SqlAlchemyContentMediaAssetRepository,
    )

    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires local Temporal")
    db = isolated_migration_db
    actor, account, asset, item = await failed_current(db)
    assert (await retry(db, actor, account, item)).outcome == "STARTED"
    async with recovery_workers(db, asset.id) as (dispatcher, entered, release, client):
        assert await dispatcher.dispatch_once()
        await asyncio.wait_for(entered.wait(), 20)
        # A is in the secure acquisition boundary, before its canonical commit.
        # Replace it through the actual canonical registration service/repository.
        async with db.sessions.begin() as session:
            replacement = await SqlAlchemyContentMediaAssetRepository(session).register(
                RegisterContentMediaAssetInput(
                    actor.creator_id,
                    asset.content_item_id,
                    "synthetic/B",
                    "video",
                    "video/mp4",
                    9,
                    "b" * 64,
                )
            )
            assert replacement and replacement.id != asset.id
        release.set()
        async with asyncio.timeout(20):
            while True:
                async with db.sessions() as session:
                    new = await session.scalar(
                        select(AnalysisExecution).where(
                            AnalysisExecution.asset_id == asset.id,
                            AnalysisExecution.generation == 1,
                        )
                    )
                    if new and new.state == "failed":
                        break
                await asyncio.sleep(0.05)
        assert new.failure_category == "stale"
        assert await AnalysisExecutionReconciler(client, db.sessions).reconcile() == 0
    current = next(
        i
        for i in (await reader(db).execute(actor)).content
        if i.content_id == asset.content_item_id
    )
    assert current.analysis_state == "waiting" and not current.retry_available
    assert (await retry(db, actor, account, item)).outcome == "STALE"
    async with db.sessions() as session:
        old = await session.get(ContentMediaAsset, asset.id)
        assert old and old.acquisition_state == "referenced"
        assert not await session.scalar(select(ContentRepresentation.id))
        assert not await session.scalar(
            select(OutboxEvent.id).where(
                OutboxEvent.event_type == "media.video_measurement.requested"
            )
        )


async def test_recovery_generation_survives_worker_restart_and_terminal_redelivery(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from temporalio import activity
    from temporalio.exceptions import ApplicationError

    from app.infrastructure.temporal import TemporalMediaAcquisitionLauncher
    from app.workflows.media_acquisition import (
        ACQUIRE_MEDIA_ACTIVITY,
        MediaAcquisitionWorkflow,
        MediaAcquisitionWorkflowInput,
    )
    from app.workflows.media_outbox import MEDIA_ACQUISITION_REQUESTED
    from app.workflows.outbox import ContentPageSyncOutboxDispatcher
    from retry_pipeline_fixture import NoProvider

    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires local Temporal")
    db = isolated_migration_db
    actor, account, asset, item = await failed_current(db)
    assert (await retry(db, actor, account, item)).outcome == "STARTED"
    client = await Client.connect("localhost:7233")
    queue, entered = f"retry-restart-{uuid4()}", asyncio.Event()
    fail = True

    @activity.defn(name=ACQUIRE_MEDIA_ACTIVITY)
    async def acquire(data: MediaAcquisitionWorkflowInput):
        entered.set()
        if fail:
            raise ApplicationError(
                "Synthetic worker restart fixture", type="MediaAcquisitionTransientError"
            )
        return data.asset_id

    markers = AnalysisStatusActivities(db.sessions)
    first = Worker(
        client,
        task_queue=queue,
        workflows=[MediaAcquisitionWorkflow],
        activities=[markers.record_analysis_execution, acquire],
    )
    task = asyncio.create_task(first.run())
    dispatcher = ContentPageSyncOutboxDispatcher(
        NoProvider(),
        session_factory=db.sessions,
        aggregate_id=asset.id,
        media_launchers={
            MEDIA_ACQUISITION_REQUESTED: TemporalMediaAcquisitionLauncher(client, queue)
        },
    )
    try:
        assert await dispatcher.dispatch_once()
        await asyncio.wait_for(entered.wait(), 20)
    finally:
        await first.shutdown()
        await task
    fail = False
    async with Worker(
        client,
        task_queue=queue,
        workflows=[MediaAcquisitionWorkflow],
        activities=[markers.record_analysis_execution, acquire],
    ):
        async with asyncio.timeout(20):
            while True:
                async with db.sessions() as session:
                    execution = await session.scalar(
                        select(AnalysisExecution).where(
                            AnalysisExecution.asset_id == asset.id,
                            AnalysisExecution.generation == 1,
                        )
                    )
                    if execution and execution.state == "completed":
                        break
                await asyncio.sleep(0.05)
        async with db.sessions.begin() as session:
            event = await session.scalar(
                select(OutboxEvent).where(
                    OutboxEvent.aggregate_id == asset.id,
                    OutboxEvent.payload["generation"].as_integer() == 1,
                )
            )
            assert event
            event.dispatched_at = None
        assert await dispatcher.dispatch_once()
    async with db.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AnalysisExecution)
                .where(AnalysisExecution.asset_id == asset.id)
            )
            == 2
        )
    # Activity fixture completion alone cannot fabricate a final artifact.
    assert (await reader(db).execute(actor)).analysis.completed_count == 0


@pytest.mark.parametrize("rotate_after_start", [False, True])
async def test_acquisition_handoff_keeps_generation_and_rejects_delayed_video_write(
    isolated_migration_db: MigrationDatabase,
    rotate_after_start: bool,
) -> None:
    from app.content.models import ContentRepresentation, ContentVideoAnalysis
    from test_analysis_recovery_handoff_integration import replace_source

    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires local Temporal")
    db = isolated_migration_db
    actor, account, asset, item = await failed_current(db)
    assert (await retry(db, actor, account, item)).outcome == "STARTED"
    video_entered, video_release = asyncio.Event(), asyncio.Event()
    async with recovery_workers(db, asset.id, video_gate=(video_entered, video_release)) as (
        dispatcher,
        acquisition_entered,
        acquisition_release,
        client,
    ):
        assert await dispatcher.dispatch_once()
        await asyncio.wait_for(acquisition_entered.wait(), 20)
        acquisition_release.set()
        async with asyncio.timeout(20):
            while True:
                async with db.sessions() as session:
                    events = list(
                        (
                            await session.scalars(
                                select(OutboxEvent).where(
                                    OutboxEvent.aggregate_id == asset.id,
                                    OutboxEvent.event_type != "media.acquisition.requested",
                                )
                            )
                        ).all()
                    )
                if len(events) == 4:
                    break
                await asyncio.sleep(0.05)
        for event in events:
            assert event.payload["generation"] == 1
            assert event.payload["source_revision"] == 1
            assert event.payload["source_sha256"] == "a" * 64
        if not rotate_after_start:
            replacement = await replace_source(db, actor, asset)
            video_event = next(
                e for e in events if e.event_type == "media.video_measurement.requested"
            )
            async with asyncio.timeout(20):
                while True:
                    await dispatcher.dispatch_once()
                    async with db.sessions() as session:
                        persisted = await session.get(OutboxEvent, video_event.id)
                        if persisted and persisted.dispatched_at is not None:
                            break
                    await asyncio.sleep(0.05)
            handle = client.get_workflow_handle(video_event.deduplication_key)
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(handle.result(), 20)
            assert not video_entered.is_set()
        else:
            async with asyncio.timeout(20):
                while not video_entered.is_set():
                    await dispatcher.dispatch_once()
                    await asyncio.sleep(0.05)
            # Producer has started and read A. Rotate before its persistence transaction,
            # proving the final write fence, rather than only the workflow-start check.
            replacement = await replace_source(db, actor, asset)
            video_release.set()
            async with asyncio.timeout(20):
                while True:
                    async with db.sessions() as session:
                        video = await session.scalar(
                            select(AnalysisExecution).where(
                                AnalysisExecution.asset_id == asset.id,
                                AnalysisExecution.stage == "video",
                                AnalysisExecution.generation == 1,
                            )
                        )
                        if video and video.state == "failed":
                            break
                    await asyncio.sleep(0.05)
            assert video.failure_category == "stale" and video.source_revision == 1
            assert ":retry1:" in video.execution_key
        assert await AnalysisExecutionReconciler(client, db.sessions).reconcile() == 0
    async with db.sessions() as session:
        assert not await session.scalar(select(ContentVideoAnalysis.id))
        assert not await session.scalar(select(ContentRepresentation.id))
        old = await session.get(AnalysisExecution, "attempt-one")
        assert old and old.state == "failed" and old.generation == 0
        acquisition = await session.scalar(
            select(AnalysisExecution).where(
                AnalysisExecution.asset_id == asset.id,
                AnalysisExecution.stage == "acquisition",
                AnalysisExecution.generation == 1,
            )
        )
        assert acquisition and acquisition.state == "completed"
        current = await session.get(ContentMediaAsset, replacement.id)
        assert current and current.sha256 == "b" * 64
    refreshed = next(
        i for i in (await reader(db).execute(actor)).content if i.content_id == item.content_id
    )
    assert refreshed.analysis_state == "waiting" and not refreshed.retry_available
