"""Dedicated disposable Temporal + PostgreSQL. All provider HTTP is mocked."""

import json
import os
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from temporalio import activity
from temporalio.client import Client
from temporalio.worker import Replayer, Worker

import app.operations.youtube_trends as operations
from app.infrastructure.persistence.trends import SqlTrendStore
from app.infrastructure.youtube_trends import YouTubeTrendProvider
from app.workflows.trends import YouTubeTrendsWorkflow
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from youtube_fixtures import transport

pytestmark = [pytest.mark.integration, pytest.mark.temporal_integration, pytest.mark.asyncio]


async def test_intent_dispatch_activity_retry_idempotency_and_history_replay(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.environ.get("RUN_YOUTUBE_TRENDS_TEMPORAL") != "1":
        pytest.skip("Requires the dedicated disposable Temporal server on 17239")
    client = await Client.connect("127.0.0.1:17239")
    db, now = isolated_migration_db, datetime.now(UTC)
    calls: list[httpx.Request] = []
    provider = YouTubeTrendProvider(
        SqlTrendStore(db.sessions), synthetic=True, transport=transport(now, calls)
    )
    attempts = 0

    @activity.defn(name="collect_youtube_trends")
    async def collect_fixture(payload: dict[str, str]) -> str:
        nonlocal attempts
        attempts += 1
        result = await provider.collect(now, profiles=(0,))
        if attempts == 1:
            raise RuntimeError("Synthetic lost acknowledgement after committed cache")
        return result

    identity = f"youtube-trends-test-{uuid4().hex}"
    async with db.sessions.begin() as session:
        await session.execute(
            text("""INSERT INTO trend_collection_intents(id,payload)
            VALUES (:id,CAST(:payload AS jsonb))"""),
            {
                "id": identity,
                "payload": json.dumps({"at": now.isoformat()}),
            },
        )
    monkeypatch.setattr(operations, "SessionLocal", db.sessions)
    async with Worker(
        client,
        task_queue=operations.QUEUE,
        workflows=[YouTubeTrendsWorkflow],
        activities=[collect_fixture],
    ):
        await operations.dispatch(client)
        handle = client.get_workflow_handle(identity)
        assert await handle.result() == "ready"
        # Recover a lost dispatch acknowledgement without starting another execution.
        async with db.sessions.begin() as session:
            await session.execute(text("UPDATE trend_collection_intents SET dispatched=false"))
        await operations.dispatch(client)
        await Replayer(workflows=[YouTubeTrendsWorkflow]).replay_workflow(
            await handle.fetch_history()
        )
    assert attempts == 2 and len(calls) == 2
    assert len(await provider.discover(now)) == 1
