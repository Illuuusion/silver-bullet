"""Real Temporal against disposable test resources; model and provider are synthetic."""

import asyncio
from os import environ
from typing import Any
from uuid import uuid4

import pytest
from temporalio.client import Client
from temporalio.worker import Worker

from app.config import get_settings
from app.creator_studio.contracts import Generate, SaveNote
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.workflows.creator_studio import CreatorStudioWorkflow, StudioInput
from app.workflows.creator_studio_activities import StudioActivities, StudioLauncher
from app.workflows.recent_import import RecentContentImportWorkflow, RecentImportInput
from app.workflows.recent_import_activities import RecentImportActivities
from test_creator_studio import script
from test_identity_integration import authenticate, signup
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_recent_import_integration import context

pytestmark = [pytest.mark.integration, pytest.mark.temporal_integration, pytest.mark.asyncio]


async def test_delete_fences_a_real_temporal_generation(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires disposable Temporal")
    db = isolated_migration_db
    issued = await signup(db)
    principal = await authenticate(db, issued)
    settings = get_settings().model_copy(
        update={
            "creator_studio_owner_id": issued.session.user_id,
            "creator_studio_enabled": True,
        }
    )
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    monkeypatch.setattr("app.workflows.creator_studio_activities.get_settings", lambda: settings)
    entered, release = asyncio.Event(), asyncio.Event()

    class Model:
        async def script(self, context: dict[str, object]):
            entered.set()
            await release.wait()
            return script(), "a" * 64

        async def interpret(self, context: dict[str, object], frames: list[str]) -> Any:
            raise AssertionError("No Reel processing authorized by this test")

    service = CreatorStudio(db.sessions)
    note = await service.save_note(
        principal, SaveNote(note="Synthetic private note", language="ru")
    )
    job = await service.generate(principal, note["id"], Generate(command_id=uuid4(), version=1))
    client = await Client.connect(
        environ.get("TEST_TEMPORAL_ADDRESS", "localhost:7233"),
        namespace=environ.get("TEST_TEMPORAL_NAMESPACE", "default"),
    )
    queue = f"studio-delete-{uuid4()}"
    activities = StudioActivities(service, Model())
    async with Worker(
        client,
        task_queue=queue,
        workflows=[CreatorStudioWorkflow],
        activities=[activities.execute, activities.fail],
    ):
        launcher = StudioLauncher(client, queue)
        identity = await launcher.start(StudioInput(job_id=job["id"]))
        assert await launcher.start(StudioInput(job_id=job["id"])) == identity
        await asyncio.wait_for(entered.wait(), 15)
        await service.delete_note(principal, note["id"])
        release.set()
        await asyncio.wait_for(client.get_workflow_handle(identity).result(), 15)
    await service.delete_note(principal, note["id"], restore=True)
    assert not (await service.detail(principal, note["id"]))["revisions"]
    history = await client.get_workflow_handle(identity).fetch_history()
    assert "Synthetic private note" not in history.to_json()


async def test_catalog_workflow_scans_multiple_pages_without_processing(
    isolated_migration_db: MigrationDatabase,
) -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires disposable Temporal")
    creator, account, _, build = await context(isolated_migration_db)
    run = await build().start(creator, account, catalog_only=True)
    assert run.import_id is not None
    client = await Client.connect(
        environ.get("TEST_TEMPORAL_ADDRESS", "localhost:7233"),
        namespace=environ.get("TEST_TEMPORAL_NAMESPACE", "default"),
    )
    queue = f"catalog-pages-{uuid4()}"
    activities = RecentImportActivities(build)
    async with Worker(
        client,
        task_queue=queue,
        workflows=[RecentContentImportWorkflow],
        activities=[activities.page, activities.fail, activities.checkpoint],
    ):
        await client.execute_workflow(
            RecentContentImportWorkflow.run,
            RecentImportInput(import_id=run.import_id),
            id=f"catalog-test:{run.import_id}",
            task_queue=queue,
        )
    result = await build().status(creator, account)
    assert result.pages == 2 and result.history_complete and result.queued_for_analysis == 0
