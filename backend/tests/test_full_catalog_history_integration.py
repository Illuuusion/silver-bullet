"""Synthetic Meta pages, real disposable PostgreSQL; no provider/media/model calls."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update

from app.content.models import ContentItem
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.persistence.studio_models import StudioJob
from app.infrastructure.pilot_insights import ReadPilotInsights
from app.social.application.content_listing_dtos import ContentPage
from app.social.application.errors import ContentSyncError, OAuthProviderError
from app.social.application.recent_import_dtos import ImportPolicy
from app.social.import_models import RecentContentImport
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_recent_import_integration import context

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_full_history_short_pages_pause_recovery_replay_and_global_ranking(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    creator, account, provider, build = await context(db)
    sample = (
        await provider.list_content_page(
            "mock-provider-credential", "mock-account-pilot", cursor=None, page_size=5
        )
    ).items[0]
    cursors: list[str | None] = []

    async def page(
        token: str, subject: str, *, cursor: str | None, page_size: int | None
    ) -> ContentPage:
        cursors.append(cursor)
        i = int(cursor or 0)
        # Deliberately short pages, including one empty page with a next cursor.
        return ContentPage(
            items=()
            if i == 2
            else tuple(
                replace(
                    sample,
                    provider_content_id=f"all-{i}-{j}",
                    thumbnail_url=None,
                    published_at=sample.fetched_at - timedelta(days=1 + i),
                    current_metrics=tuple(
                        replace(m, metric_value=Decimal(i * 10 + j)) for m in sample.current_metrics
                    ),
                )
                for j in range(3)
            ),
            next_cursor=str(i + 1) if i < 24 else None,
        )

    monkeypatch.setattr(provider, "list_content_page", page)
    first, duplicate = await asyncio.gather(
        *(build().start(creator, account, catalog_only=True, full_history=True) for _ in range(2))
    )
    assert first.import_id is not None and duplicate.import_id == first.import_id
    for i in range(4):
        result = await build().page(first.import_id, i)
        assert result.status.state == "importing"
    # Acknowledgement loss replays the page without a second provider call or insert.
    assert (await build().page(first.import_id, 3)).status.pages == 4
    assert len(cursors) == 4
    paused = await build().pause(creator, account)
    assert paused.state == "paused" and paused.pages == 4
    assert (await build().page(first.import_id, 4)).status.state == "paused"
    resumed = await build().start(creator, account, catalog_only=True, full_history=True)
    assert resumed.import_id is not None and resumed.import_id != first.import_id
    assert resumed.pages == 4
    assert (await build().checkpoint(resumed.import_id))[:2] == (4, True)
    for i in range(4, 10):
        await build().page(resumed.import_id, i)
    await build().fail(resumed.import_id, "network_failure")
    restarted = await build().start(creator, account, catalog_only=True, full_history=True)
    assert restarted.import_id is not None
    for i in range(10, 25):
        await build().page(restarted.import_id, i)
    status = await build().status(creator, account)
    assert status.history_complete and status.state == "completed" and status.pages == 25
    assert status.imported == 72 and status.oldest_found_at == sample.fetched_at - timedelta(
        days=25
    )
    assert status.checkpoint_at is not None and not status.continuation_available
    assert cursors == [None, *map(str, range(1, 25))]
    ranked = await ReadPilotInsights(db.sessions).execute(creator, account, sort="views", limit=10)
    assert ranked[0].media_id == "all-24-2"
    assert len(await ReadPilotInsights(db.sessions).execute(creator, account, offset=50)) == 22
    repeated = await build().start(creator, account, catalog_only=True, full_history=True)
    assert repeated.import_id is not None
    for i in range(25):
        await build().page(repeated.import_id, i)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == 72
        assert not await session.scalar(select(StudioJob.id).limit(1))
        assert not await session.scalar(
            select(OutboxEvent.id)
            .where(OutboxEvent.event_type == "media.acquisition.requested")
            .limit(1)
        )
        row = await session.get(RecentContentImport, repeated.import_id)
        assert row is not None and not row.seen_ids and len(row.cursor_hashes) <= 256
    for command in (
        build().start(uuid4(), account, catalog_only=True, full_history=True),
        build().pause(uuid4(), account),
    ):
        with pytest.raises(ContentSyncError):
            await command


async def test_full_history_rate_limit_resume_and_partial_insights_never_claim_completion(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    creator, account, provider, build = await context(db)
    original = provider.list_content_page
    calls = 0

    async def limited(
        token: str, subject: str, *, cursor: str | None, page_size: int | None
    ) -> ContentPage:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OAuthProviderError("rate_limited", retry_after=180)
        return await original(token, subject, cursor=cursor, page_size=page_size)

    monkeypatch.setattr(provider, "list_content_page", limited)
    run = await build().start(creator, account, catalog_only=True, full_history=True)
    assert run.import_id is not None
    await build().page(run.import_id, 0)
    from temporalio.exceptions import ApplicationError

    from app.workflows.recent_import import RecentImportPageInput
    from app.workflows.recent_import_activities import RecentImportActivities

    with pytest.raises(ApplicationError):
        await RecentImportActivities(build).page(
            RecentImportPageInput(import_id=run.import_id, page_number=1)
        )
    status = await build().status(creator, account)
    assert status.retry_at is not None and status.retry_at > datetime.now(UTC) + timedelta(
        seconds=170
    )
    with pytest.raises(ContentSyncError, match="rate_limited"):
        await build().start(creator, account, catalog_only=True, full_history=True)
    assert calls == 2
    async with db.sessions.begin() as session:
        await session.execute(
            update(RecentContentImport).values(retry_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    resumed = await build().start(creator, account, catalog_only=True, full_history=True)
    assert resumed.import_id is not None
    await build().page(resumed.import_id, 1)
    assert (await build().status(creator, account)).history_complete

    async def partial(
        token: str, subject: str, *, cursor: str | None, page_size: int | None
    ) -> ContentPage:
        result = await original(token, subject, cursor=cursor, page_size=page_size)
        return replace(
            result,
            items=tuple(replace(item, metrics_error="permission_denied") for item in result.items),
        )

    monkeypatch.setattr(provider, "list_content_page", partial)
    run = await build().start(creator, account, catalog_only=True, full_history=True)
    assert run.import_id is not None
    await build().page(run.import_id, 0)
    await build().page(run.import_id, 1)
    status = await build().status(creator, account)
    assert status.state == "partial" and not status.history_complete and status.coverage_error


async def test_full_history_is_catalog_only() -> None:
    with pytest.raises(ValueError, match="catalog-only"):
        ImportPolicy(full_history=True)


@pytest.mark.temporal_integration
async def test_temporal_continues_full_history_beyond_a_bounded_workflow(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    from os import environ

    from temporalio.api.enums.v1 import EventType
    from temporalio.client import Client
    from temporalio.worker import Worker

    from app.workflows.recent_import import RecentContentImportWorkflow, RecentImportInput
    from app.workflows.recent_import_activities import RecentImportActivities

    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires disposable Temporal")
    creator, account, provider, build = await context(isolated_migration_db)
    original = provider.list_content_page
    sample = (
        await original("mock-provider-credential", "mock-account-pilot", cursor=None, page_size=5)
    ).items[0]

    async def page(
        token: str, subject: str, *, cursor: str | None, page_size: int | None
    ) -> ContentPage:
        i = int(cursor or 0)
        return ContentPage(
            items=(replace(sample, provider_content_id=f"workflow-{i}", thumbnail_url=None),),
            next_cursor=str(i + 1) if i < 21 else None,
        )

    monkeypatch.setattr(provider, "list_content_page", page)
    run = await build().start(creator, account, catalog_only=True, full_history=True)
    assert run.import_id is not None
    client = await Client.connect(environ.get("TEST_TEMPORAL_ADDRESS", "localhost:7233"))
    activities = RecentImportActivities(build)
    queue = f"full-history-{uuid4()}"
    async with Worker(
        client,
        task_queue=queue,
        workflows=[RecentContentImportWorkflow],
        activities=[activities.page, activities.fail, activities.checkpoint],
        max_concurrent_activities=2,
    ):
        handle = await client.start_workflow(
            RecentContentImportWorkflow.run,
            RecentImportInput(import_id=run.import_id),
            id=f"full-history-test:{run.import_id}",
            task_queue=queue,
        )
        await asyncio.wait_for(handle.result(), 120)
    status = await build().status(creator, account)
    assert status.history_complete and status.pages == 22 and status.created == 22
    first = client.get_workflow_handle(handle.id, run_id=handle.first_execution_run_id)
    history = await first.fetch_history()
    assert any(
        e.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW
        for e in history.events
    )
    serialized = history.to_json()
    assert (
        "mock-provider-credential" not in serialized and "media.example.invalid" not in serialized
    )


async def test_full_history_and_pause_require_owned_session_origin_and_csrf(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import AsyncGenerator

    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.api.recent_import import get_recent_import
    from app.config import get_settings
    from app.identity.security import csrf_token
    from app.infrastructure.database import get_session
    from app.infrastructure.persistence.recent_imports import SqlAlchemyRecentImportUnitOfWork
    from app.infrastructure.platforms.instagram.mock_content import MockInstagramContentProvider
    from app.main import app
    from app.social.application.recent_import import RecentContentImport as ImportService
    from test_browser_connections_integration import BASIC, INSIGHTS, connect, setup
    from test_identity_integration import signup

    db = isolated_migration_db
    connections, actor, vault, authorization, _, issued = await setup(db)
    connected = await connect(connections, actor, authorization)
    outsider = await signup(db, "other-full-scan@example.com")
    monkeypatch.setenv("APP_WEB_ORIGIN", "https://localhost")
    get_settings.cache_clear()
    service = ImportService(
        vault,
        MockInstagramContentProvider(),
        SqlAlchemyRecentImportUnitOfWork(db.sessions),
        basic_scope=BASIC,
        insights_scope=INSIGHTS,
    )

    async def session() -> AsyncGenerator[AsyncSession]:
        async with db.sessions() as value:
            yield value

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_recent_import] = lambda: service
    path = f"/api/v1/social-accounts/instagram/{connected.social_account_id}"
    body = {"catalog_only": True, "full_history": True}
    headers = {"Origin": "https://localhost", "X-CSRF-Token": csrf_token(issued.secret)}
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://localhost",
            cookies={"__Host-superapp_session": issued.secret},
        ) as client:
            assert (await client.post(path + "/import", json=body)).status_code == 403
            assert (
                await client.post(
                    path + "/import",
                    json=body,
                    headers={**headers, "Origin": "https://foreign.invalid"},
                )
            ).status_code == 403
            run = await client.post(path + "/import", json=body, headers=headers)
            assert run.status_code == 202 and run.json()["full_history"] is True
            assert (await client.post(path + "/import-pause")).status_code == 403
            paused = await client.post(path + "/import-pause", headers=headers)
            assert paused.status_code == 200 and paused.json()["state"] == "paused"
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://localhost",
            cookies={"__Host-superapp_session": outsider.secret},
        ) as client:
            foreign = {"Origin": "https://localhost", "X-CSRF-Token": csrf_token(outsider.secret)}
            assert (
                await client.post(path + "/import", json=body, headers=foreign)
            ).status_code == 409
            assert (await client.post(path + "/import-pause", headers=foreign)).status_code == 404
            assert (await client.get(path + "/import-status")).status_code == 404
        async with db.sessions() as value:
            assert not await value.scalar(select(ContentItem.id).limit(1))
            assert not await value.scalar(select(StudioJob.id).limit(1))
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()
