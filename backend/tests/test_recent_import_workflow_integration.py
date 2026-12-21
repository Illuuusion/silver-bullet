"""Actual Temporal retry/recovery and history hygiene over real PostgreSQL."""

import asyncio
from os import environ
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from temporalio import activity
from temporalio.client import Client
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

from app.content.models import ContentItem, MetricSnapshot
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.temporal import (
    TemporalContentPageSyncLauncher,
    TemporalRecentImportLauncher,
)
from app.workflows.outbox import ContentPageSyncOutboxDispatcher
from app.workflows.recent_import import RecentContentImportWorkflow, RecentImportPageInput
from app.workflows.recent_import_activities import RecentImportActivities
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_recent_import_integration import context

pytestmark = [pytest.mark.integration, pytest.mark.temporal_integration, pytest.mark.asyncio]


async def test_worker_restart_after_committed_page_recovers_without_duplicates(
    isolated_migration_db: MigrationDatabase,
) -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires local Temporal")
    db = isolated_migration_db
    creator, account, _, build = await context(db)
    started = await build().start(creator, account)
    assert started.import_id is not None
    client = await Client.connect(environ.get("TEST_TEMPORAL_ADDRESS", "localhost:7233"))
    queue = f"stage16b-restart-{uuid4()}"
    committed = asyncio.Event()
    normal = RecentImportActivities(build)

    @activity.defn(name="import_recent_content_page")
    async def interrupted(data: RecentImportPageInput) -> str:
        await build().page(data.import_id, data.page_number)
        committed.set()
        raise ApplicationError("Simulated response loss after commit", type="ImportTransientError")

    dispatcher = ContentPageSyncOutboxDispatcher(
        TemporalContentPageSyncLauncher(client),
        recent_import_launcher=TemporalRecentImportLauncher(client, queue),
        session_factory=db.sessions,
    )
    first = Worker(
        client,
        task_queue=queue,
        workflows=[RecentContentImportWorkflow],
        activities=[interrupted, normal.fail, normal.checkpoint],
    )
    first_task = asyncio.create_task(first.run())
    try:
        assert await dispatcher.dispatch_once()
        await asyncio.wait_for(committed.wait(), 20)
    finally:
        await first.shutdown()
        await first_task
    async with Worker(
        client,
        task_queue=queue,
        workflows=[RecentContentImportWorkflow],
        activities=[normal.page, normal.fail, normal.checkpoint],
    ):
        await asyncio.wait_for(
            client.get_workflow_handle(f"recent-import:{started.import_id}").result(), 30
        )
    result = await build().status(creator, account)
    assert result.state == "completed" and result.created == 4 and result.pages == 2
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == 4
        assert await session.scalar(select(func.count()).select_from(MetricSnapshot)) == 11
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.event_type == "media.acquisition.requested")
            )
            == 4
        )
    history = await client.get_workflow_handle(f"recent-import:{started.import_id}").fetch_history()
    serialized = str(history.to_json())
    for secret in (
        "mock-provider-credential",
        "access_token",
        "secret_ref",
        "media.example.invalid",
        "mock-cursor",
    ):
        assert secret not in serialized


async def test_terminal_status_write_retries_without_more_provider_work(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from app.workflows.recent_import import RecentImportInput

    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires local Temporal")
    creator, account, _, build = await context(isolated_migration_db)
    started = await build().start(creator, account)
    assert started.import_id is not None
    client = await Client.connect(environ.get("TEST_TEMPORAL_ADDRESS", "localhost:7233"))
    queue = f"stage16b-terminal-{uuid4()}"
    page_attempts, status_attempts = 0, 0

    @activity.defn(name="import_recent_content_page")
    async def permanent(data: RecentImportPageInput) -> str:
        nonlocal page_attempts
        page_attempts += 1
        raise ApplicationError(
            "Provider unavailable", type="ImportPermanentError", non_retryable=True
        )

    @activity.defn(name="fail_recent_content_import")
    async def status_retry(data: RecentImportInput) -> None:
        nonlocal status_attempts
        status_attempts += 1
        if status_attempts == 1:
            raise ApplicationError("Status persistence unavailable", type="TemporaryStatusError")
        await build().fail(data.import_id, "temporarily_unavailable")

    async with Worker(
        client,
        task_queue=queue,
        workflows=[RecentContentImportWorkflow],
        activities=[permanent, status_retry, RecentImportActivities(build).checkpoint],
    ):
        await asyncio.wait_for(
            client.execute_workflow(
                RecentContentImportWorkflow.run,
                RecentImportInput(import_id=started.import_id),
                id=f"recent-import:{started.import_id}",
                task_queue=queue,
            ),
            20,
        )
    assert page_attempts == 1 and status_attempts == 2
    assert (await build().status(creator, account)).state == "failed"
