"""Actual externally closed Temporal runs cannot strand the application projection."""

import asyncio
from datetime import timedelta
from os import environ
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update
from temporalio import activity
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError
from temporalio.worker import Worker

from analysis_reconciliation_workflow_fixture import UnobservedTerminalWorkflow
from app.content.models import ContentMediaAsset
from app.infrastructure.persistence.analysis_execution import AnalysisExecution
from app.infrastructure.persistence.analysis_reconciliation import AnalysisExecutionReconciler
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.media_acquisition import (
    ACQUIRE_MEDIA_ACTIVITY,
    MediaAcquisitionWorkflow,
    MediaAcquisitionWorkflowInput,
)
from test_analysis_reconciliation_integration import age
from test_creator_workspace_integration import imported_context, reader
from test_creator_workspace_integration import mock_mode as mock_mode
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.temporal_integration, pytest.mark.asyncio]


@pytest.mark.parametrize(
    "mode,status",
    [
        ("failed", WorkflowExecutionStatus.FAILED),
        ("canceled", WorkflowExecutionStatus.CANCELED),
        ("terminated", WorkflowExecutionStatus.TERMINATED),
        ("completed", WorkflowExecutionStatus.COMPLETED),
    ],
)
async def test_actual_terminal_statuses(
    isolated_migration_db: MigrationDatabase, mode: str, status: WorkflowExecutionStatus
) -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires local Temporal")
    db = isolated_migration_db
    actor, _ = await imported_context(db)
    async with db.sessions() as session:
        asset_id = await session.scalar(select(ContentMediaAsset.id).limit(1))
    assert asset_id
    async with db.sessions.begin() as session:
        await session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.aggregate_id == asset_id)
            .values(dispatched_at=func.clock_timestamp())
        )
    client = await Client.connect("localhost:7233")
    queue = f"stage16c-external-close-{uuid4()}"
    async with Worker(
        client,
        task_queue=queue,
        workflows=[UnobservedTerminalWorkflow],
        activities=[AnalysisStatusActivities(db.sessions).record_analysis_execution],
    ):
        handle = await client.start_workflow(
            UnobservedTerminalWorkflow.run,
            args=[asset_id, mode],
            id=f"external-close-{uuid4()}",
            task_queue=queue,
        )
        async with asyncio.timeout(20):
            while True:
                async with db.sessions() as session:
                    if await session.scalar(select(AnalysisExecution.execution_key)):
                        break
                await asyncio.sleep(0.05)
        if mode == "canceled":
            await handle.cancel()
        elif mode == "terminated":
            await handle.terminate()
        if mode == "completed":
            await asyncio.wait_for(handle.result(), 20)
        else:
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(handle.result(), 20)
        assert (await handle.describe()).status == status
    await age(db)
    reconciler = AnalysisExecutionReconciler(client, db.sessions)
    assert await reconciler.reconcile() == 1
    assert await reconciler.reconcile() == 0
    result = await reader(db).execute(actor)
    assert result.analysis.completed_count == 0 and result.analysis.running_count == 0
    assert result.analysis.failed_count == int(mode != "completed")
    assert result.analysis.waiting_count == int(mode == "completed")


async def timed_out_execution(db: MigrationDatabase, asset_id: UUID) -> Client:
    """Production acquisition workflow, shortened server execution timeout, real marker."""
    client = await Client.connect("localhost:7233")
    queue = f"stage16c-timeout-{uuid4()}"
    entered = asyncio.Event()

    @activity.defn(name=ACQUIRE_MEDIA_ACTIVITY)
    async def acquire(data: MediaAcquisitionWorkflowInput) -> UUID:
        entered.set()
        await asyncio.sleep(5)
        return data.asset_id

    worker = Worker(
        client,
        task_queue=queue,
        workflows=[MediaAcquisitionWorkflow],
        activities=[AnalysisStatusActivities(db.sessions).record_analysis_execution, acquire],
    )
    task = asyncio.create_task(worker.run())
    try:
        handle = await client.start_workflow(
            MediaAcquisitionWorkflow.run,
            MediaAcquisitionWorkflowInput(asset_id=asset_id, source_revision=1),
            id=f"stage16c-external-timeout-{uuid4()}",
            task_queue=queue,
            execution_timeout=timedelta(seconds=3),
        )
        await asyncio.wait_for(entered.wait(), 20)
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(handle.result(), 20)
        assert (await handle.describe()).status == WorkflowExecutionStatus.TIMED_OUT
    finally:
        await worker.shutdown()
        await task
    return client


async def test_real_timeout_runtime_restart_and_terminal_polling(
    isolated_migration_db: MigrationDatabase,
) -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires local Temporal")
    db = isolated_migration_db
    actor, _ = await imported_context(db)
    async with db.sessions() as session:
        asset_id = await session.scalar(select(ContentMediaAsset.id).limit(1))
    assert asset_id
    # Reproduce the reviewer's dispatched/otherwise unobserved case exactly.
    async with db.sessions.begin() as session:
        await session.execute(update(OutboxEvent).values(dispatched_at=func.clock_timestamp()))
    client = await timed_out_execution(db, asset_id)
    before = await reader(db).execute(actor)
    assert before.analysis.running_count == 1 and before.analysis.waiting_count == 3
    assert before.state == "analyzing" and before.poll_after_seconds == 10
    # The workflow worker has stopped. A fresh backend runtime reconciles only persisted data.
    await age(db)
    reconcile = AnalysisExecutionReconciler(client, db.sessions)
    assert await reconcile.reconcile() == 1
    assert (
        await AnalysisExecutionReconciler(client, db.sessions).reconcile()
        == 0
    )
    async with db.sessions() as session:
        row = await session.scalar(select(AnalysisExecution))
        assert row and row.state == "failed" and row.finished_at
    after = await reader(db).execute(actor)
    assert after.analysis.running_count == 0 and after.analysis.failed_count == 1
    assert after.analysis.completed_count == 0 and after.analysis.waiting_count == 3
    assert after.state != "analyzing" and after.poll_after_seconds is None
