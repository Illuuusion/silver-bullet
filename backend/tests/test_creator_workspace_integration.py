"""Actual canonical PostgreSQL counts, API reads, and source-scoped observations."""

import asyncio
from dataclasses import replace
from typing import Any
from uuid import uuid4

import pytest
from alembic import command
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select, update

from app.api.account_scope import scoped_principal
from app.api.routes.workspace import get_workspace
from app.api.session_auth import get_authenticated_creator
from app.config import get_settings
from app.content.models import ContentMediaAsset, ContentRepresentation
from app.dev.workspace_fixture import transition_fixture
from app.infrastructure.persistence.creator_workspace import GetCreatorWorkspace
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.main import app
from app.social.application.browser_connections import ConnectionActor
from app.social.models import SocialConnection, SocialConnectionStatus
from app.workflows.analysis_status import AnalysisStatusInput
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from test_browser_connections_integration import BASIC, INSIGHTS, connect, setup
from test_decision_outcome_integration import (
    _seed as seed_decision,  # pyright: ignore[reportPrivateUsage]
)
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_recent_import_integration import context, finish

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def mock_mode(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_ENVIRONMENT", "development")
    monkeypatch.setenv("APP_INSTAGRAM_INTEGRATION_MODE", "mock")
    monkeypatch.setenv("APP_INSTAGRAM_MOCK_ACCOUNT_ID", "mock-workspace")
    monkeypatch.setenv("APP_WEB_ORIGIN", "http://localhost:3000")
    monkeypatch.setenv(
        "APP_INSTAGRAM_REDIRECT_URI", "http://localhost:3000/connect/instagram/callback"
    )
    monkeypatch.setenv("APP_TOKEN_VAULT_MASTER_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def reader(db: MigrationDatabase) -> GetCreatorWorkspace:
    return GetCreatorWorkspace(basic_scope=BASIC, insights_scope=INSIGHTS, sessions=db.sessions)


async def imported_context(db: MigrationDatabase):
    creator, account, _, build = await context(db)
    run = await build().start(creator, account)
    assert run.import_id is not None
    await finish(build(), run.import_id)
    # Real owner/session relationships, not provider resource identity.
    async with db.sessions() as session:
        from app.creators.models import Creator
        from app.identity.models import UserSession

        owner = await session.scalar(select(Creator.owner_user_id).where(Creator.id == creator))
        session_id = await session.scalar(
            select(UserSession.id).where(UserSession.user_id == owner)
        )
    assert owner and session_id
    return ConnectionActor(user_id=owner, session_id=session_id, creator_id=creator), account


@pytest.mark.parametrize("completed,failed", [(0, 0), (2, 0), (3, 1), (4, 0), (0, 4)])
async def test_canonical_counts_read_only_api_and_query_bound(
    isolated_migration_db: MigrationDatabase,
    completed: int,
    failed: int,
) -> None:
    db = isolated_migration_db
    actor, account = await imported_context(db)
    initial = await reader(db).execute(actor)
    assert initial.analysis.total_imported == initial.analysis.queued_count == 4
    assert initial.results.decision is None
    if completed or failed:
        await transition_fixture(
            account,
            "failed" if failed else "completed" if completed == 4 else "running",
            completed=completed,
            sessions=db.sessions,
        )
    calls: list[str] = []

    def record_sql(
        _conn: Any, _cursor: Any, statement: str, _parameters: Any, _context: Any, _many: Any
    ) -> None:
        calls.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", record_sql)
    try:
        projection = await reader(db).execute(actor)
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", record_sql)
    a = projection.analysis
    assert (a.total_imported, a.completed_count, a.failed_count) == (4, completed, failed)
    assert (
        a.total_imported
        == a.completed_count + a.failed_count + a.running_count + a.queued_count + a.waiting_count
    )
    assert projection.results.representation_count == completed
    assert not projection.results.decision_available
    assert len(calls) <= 7
    assert all(statement.lstrip().startswith(("SELECT", "WITH")) for statement in calls)
    assert projection.state == (
        "analysis_complete"
        if completed == 4
        else "analysis_failed"
        if failed == 4
        else "partially_analyzed"
        if completed
        else "analysis_queued"
    )
    assert all(not item.retry_available for item in projection.content)
    # Route-level principal uses the same canonical owner; GET performs no writes.
    from types import SimpleNamespace

    principal = SimpleNamespace(
        creator=SimpleNamespace(id=actor.creator_id),
        social_account_id=account,
        principal=SimpleNamespace(
            user=SimpleNamespace(id=actor.user_id), session=SimpleNamespace(id=actor.session_id)
        ),
    )
    app.dependency_overrides[get_authenticated_creator] = lambda: principal
    app.dependency_overrides[get_workspace] = lambda: reader(db)
    app.dependency_overrides[scoped_principal] = lambda: principal
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/v1/workspace/status")
            assert (
                response.status_code == 200
                and response.headers["cache-control"] == "private, no-store"
            )
            assert response.json()["analysis"]["completed_count"] == completed
            wire = response.text
            for forbidden in (
                "storage_key",
                "source_url",
                "execution_key",
                "raw_payload",
                "access_token",
                "media-acquisition:",
            ):
                assert forbidden not in wire
            assert (await client.get("/api/v1/workspace/status?start=true")).status_code == 400
    finally:
        app.dependency_overrides.clear()
    async with db.sessions() as session:
        assert (
            await session.scalar(select(func.count()).select_from(ContentRepresentation))
            == completed
        )
        # Synthetic facts now use one atomic production assembly intent per completion.
        # Stage 16F adds exactly one coalesced account refresh intent.
        assert await session.scalar(select(func.count()).select_from(OutboxEvent)) == 6 + completed
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.event_type == "decision.refresh.requested")
            )
            == 1
        )


async def test_connection_import_partial_and_reconnect_states(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    service, actor, _, provider, _, _ = await setup(db)
    assert (await reader(db).execute(actor)).state == "no_instagram"
    await connect(service, actor, provider)
    assert (await reader(db).execute(actor)).state == "connected_no_import"
    async with db.sessions.begin() as session:
        await session.execute(update(SocialConnection).values(status=SocialConnectionStatus.ERROR))
    assert (await reader(db).execute(actor)).state == "connection_error"
    await connect(service, actor, provider)
    assert (await reader(db).execute(actor)).state == "connected_no_import"


async def test_partial_import(isolated_migration_db: MigrationDatabase) -> None:
    db = isolated_migration_db
    # Partial import is independently visible while downstream work is queued.
    creator, account, _, build = await context(db, fault="transient")
    run = await build().start(creator, account)
    assert run.import_id
    owned = ConnectionActor(user_id=uuid4(), session_id=uuid4(), creator_id=creator)
    assert (await reader(db).execute(owned)).state == "importing"
    await build().page(run.import_id, 0)
    await build().fail(run.import_id, "temporarily_unavailable")
    projection = await reader(db).execute(owned)
    assert projection.import_status.state == "partial"
    assert projection.analysis.total_imported == projection.import_status.imported_count == 4


async def test_execution_idempotency_retry_revision_fence_and_completion_authority(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    actor, account = await imported_context(db)
    async with db.sessions() as session:
        asset = await session.scalar(select(ContentMediaAsset).limit(1))
    assert asset
    markers = AnalysisStatusActivities(db.sessions)
    data = AnalysisStatusInput("test-run:1", asset.id, "acquisition", "running", 1)
    await asyncio.gather(*(markers.record_analysis_execution(data) for _ in range(4)))
    assert (await reader(db).execute(actor)).analysis.running_count == 1
    await markers.record_analysis_execution(replace(data, state="failed"))
    await markers.record_analysis_execution(data)  # delayed duplicate cannot regress a terminal run
    assert (await reader(db).execute(actor)).analysis.failed_count == 1
    await markers.record_analysis_execution(replace(data, execution_key="test-run:2"))
    assert (await reader(db).execute(actor)).analysis.running_count == 1
    async with db.sessions.begin() as session:
        await session.execute(
            update(ContentMediaAsset)
            .where(ContentMediaAsset.id == asset.id)
            .values(source_revision=2)
        )
    assert (await reader(db).execute(actor)).analysis.failed_count == 0
    # Optional measurements absent is valid; committed builder output is sufficient.
    await transition_fixture(account, "completed", sessions=db.sessions)
    assert (await reader(db).execute(actor)).analysis.completed_count == 4
    async with db.sessions.begin() as session:
        await session.execute(
            update(ContentMediaAsset)
            .where(ContentMediaAsset.id == asset.id)
            .values(sha256="b" * 64)
        )
    assert (await reader(db).execute(actor)).analysis.completed_count == 3


async def test_decision_available_uses_existing_presentation(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db)
    service, actor, _, provider, _, _ = await setup(db)
    await connect(service, actor, provider)
    async with db.sessions.begin() as session:
        # Canonical exact ownership is enforced by the reused connection projection.
        await session.execute(
            update(SocialConnection)
            .where(SocialConnection.creator_id == actor.creator_id)
            .values(creator_id=creator, social_account_id=account)
        )
    value = await reader(db).execute(replace(actor, creator_id=creator))
    assert value.results.decision_available and value.results.decision
    assert value.results.decision.decision_id == decision
    assert value.state == "ready_for_results"


async def test_execution_migration_roundtrip_and_retention_guard(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0042_recent_content_import")
        command.upgrade(alembic_config(), "head")
    actor, account = await imported_context(db)
    await transition_fixture(account, "running", sessions=db.sessions)
    from sqlalchemy.exc import DBAPIError

    from historical_migration_copy import historical_copy

    # Current checkpoints must be retained, before older lifecycle guards run.
    with migration_url(db.url), pytest.raises(DBAPIError, match="0060 contains checkpoints"):
        command.downgrade(alembic_config(), "0042_recent_content_import")
    # Independently populate the actual historical schema. No checkpoint or
    # identity is deleted from the current-schema fixture to get past a guard.
    async with historical_copy(db, "0050") as historical:
        with (
            migration_url(historical.url),
            pytest.raises(RuntimeError, match="credential lifecycle history"),
        ):
            command.downgrade(alembic_config(), "0042_recent_content_import")
    async with historical_copy(db, "0043_analysis_execution") as historical:
        with (
            migration_url(historical.url),
            pytest.raises(RuntimeError, match="execution observations"),
        ):
            command.downgrade(alembic_config(), "0042_recent_content_import")
    assert (await reader(db).execute(actor)).analysis.running_count == 4
