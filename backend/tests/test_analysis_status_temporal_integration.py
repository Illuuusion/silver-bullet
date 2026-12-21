"""Real Temporal execution observations survive retry/restart without claiming artifacts."""

import asyncio
from os import environ
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from temporalio import activity
from temporalio.client import Client, WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

from app.content.models import ContentMediaAsset
from app.infrastructure.persistence.analysis_execution import AnalysisExecution
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.media_acquisition import (
    ACQUIRE_MEDIA_ACTIVITY,
    MediaAcquisitionWorkflow,
    MediaAcquisitionWorkflowInput,
)
from test_creator_workspace_integration import imported_context, reader
from test_creator_workspace_integration import mock_mode as mock_mode
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.temporal_integration, pytest.mark.asyncio]


async def test_execution_observations_retry_restart_and_failure(
    isolated_migration_db: MigrationDatabase,
) -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires local Temporal")
    db = isolated_migration_db
    actor, _ = await imported_context(db)
    async with db.sessions() as session:
        asset_id = await session.scalar(select(ContentMediaAsset.id).limit(1))
    assert asset_id
    assert (await reader(db).execute(actor)).analysis.queued_count == 4
    client = await Client.connect("localhost:7233")
    queue = f"stage16c-status-{uuid4()}"
    entered = asyncio.Event()
    fail = True
    permanent = False

    @activity.defn(name=ACQUIRE_MEDIA_ACTIVITY)
    async def acquire(data: MediaAcquisitionWorkflowInput) -> UUID:
        entered.set()
        if permanent:
            raise ApplicationError("Synthetic terminal fixture", non_retryable=True)
        if fail:
            raise ApplicationError("Synthetic retry fixture")
        return data.asset_id

    markers = AnalysisStatusActivities(db.sessions)
    first = Worker(
        client,
        task_queue=queue,
        workflows=[MediaAcquisitionWorkflow],
        activities=[markers.record_analysis_execution, acquire],
    )
    task = asyncio.create_task(first.run())
    handle = await client.start_workflow(
        MediaAcquisitionWorkflow.run,
        MediaAcquisitionWorkflowInput(asset_id=asset_id, source_revision=1),
        id=f"stage16c-restart-{uuid4()}",
        task_queue=queue,
    )
    try:
        await asyncio.wait_for(entered.wait(), 20)
        assert (await reader(db).execute(actor)).analysis.running_count == 1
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
        assert await asyncio.wait_for(handle.result(), 20) == asset_id
        async with db.sessions() as session:
            completed = await session.scalar(
                select(AnalysisExecution).where(AnalysisExecution.asset_id == asset_id)
            )
        assert completed and completed.state == "completed"
        # Workflow completion is not analysis completion: no representation exists.
        assert (await reader(db).execute(actor)).analysis.completed_count == 0
        permanent = True
        failed = await client.start_workflow(
            MediaAcquisitionWorkflow.run,
            MediaAcquisitionWorkflowInput(asset_id=asset_id, source_revision=1),
            id=f"stage16c-failure-{uuid4()}",
            task_queue=queue,
        )
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(failed.result(), 20)
        assert (await reader(db).execute(actor)).analysis.failed_count == 1
        history = await failed.fetch_history()
        serialized = str(history.to_json())
        for forbidden in ("mock-provider-credential", "media.example.invalid", "storage_key"):
            assert forbidden not in serialized
