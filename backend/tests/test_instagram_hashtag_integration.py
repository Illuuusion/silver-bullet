"""Disposable PostgreSQL tests for request reservations and actual session/CSRF fences."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.trends import hashtag_provider
from app.config import get_settings
from app.identity.security import csrf_token
from app.infrastructure.database import get_session
from app.infrastructure.instagram_hashtag_trends import InstagramHashtagTrendProvider
from app.infrastructure.persistence.instagram_hashtags import SqlHashtagStore
from app.infrastructure.persistence.trend_library import TrendLibrary
from app.main import app
from instagram_hashtag_fixtures import hashtag_transport
from test_identity_integration import signup
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_atomic_probe_rolling_limit_cache_expiry_and_restart(
    isolated_migration_db: MigrationDatabase,
) -> None:
    now = datetime.now(UTC)
    store = SqlHashtagStore(isolated_migration_db.sessions)
    account = str(uuid4())
    assert sorted(
        await asyncio.gather(*(store.reserve(account, "study", now) for _ in range(8)))
    ) == ["rate_limit"] * 7 + ["reserved"]
    restarted = SqlHashtagStore(isolated_migration_db.sessions)
    assert await restarted.reserve(account, "study", now + timedelta(hours=2)) == "probe_exhausted"
    await store.cache("results-test", {"status": "empty"}, now + timedelta(minutes=15))
    assert await restarted.cached("results-test", now) == {"status": "empty"}
    assert await restarted.cached("results-test", now + timedelta(minutes=16)) is None
    assert await restarted.cached("another-owner:results-test", now) is None
    # Real sliding window, not calendar-week reset; tags are accounted across processes.
    another = str(uuid4())
    await store.cache(
        "ledger:" + another,
        {
            "tags": {f"tag{i}": now.isoformat() for i in range(30)},
            "requests": [],
            "probe_spent": False,
        },
        now + timedelta(days=7),
    )
    assert await store.reserve(another, "study", now) == "hashtag_limit"
    assert await store.reserve(another, "study", now + timedelta(days=7, seconds=1)) == "reserved"


async def test_authenticated_search_save_reload_and_workspace_isolation(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_migration_db
    owner = await signup(db)
    other = await signup(db, "another-hashtag@example.com")
    monkeypatch.setenv("APP_WEB_ORIGIN", "https://localhost")
    get_settings.cache_clear()
    provider = InstagramHashtagTrendProvider(
        SqlHashtagStore(db.sessions),
        owner_id=owner.session.user_id,
        enabled=True,
        synthetic=True,
        transport=hashtag_transport(),
    )
    app.dependency_overrides[hashtag_provider] = lambda: provider

    async def session_dependency() -> AsyncGenerator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    app.dependency_overrides[get_session] = session_dependency
    monkeypatch.setattr("app.api.routes.trends.TrendLibrary", lambda: TrendLibrary(db.sessions))
    base = "/api/v1/workspace/trends"
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://localhost"
        ) as client:
            assert (await client.get(base + "/instagram-hashtags")).status_code == 401
            client.cookies.set("__Host-superapp_session", owner.secret)
            headers = {"Origin": "https://localhost", "X-CSRF-Token": csrf_token(owner.secret)}
            command = {"hashtag": "#study", "confirm": True}
            assert (
                await client.post(base + "/instagram-hashtags/search", json=command)
            ).status_code == 403
            status = await client.get(base + "/instagram-hashtags")
            assert status.json()["status"] == "synthetic"
            searched = await client.post(
                base + "/instagram-hashtags/search", json=command, headers=headers
            )
            assert searched.status_code == 200, searched.text
            result = searched.json()
            assert result["status"] == "ok" and result["requests_sent"] == 3
            url = result["items"]["popular"][0]["permalink"]
            saved = await client.post(
                base + "/library",
                json={"url": url, "description": "Моя собственная идея"},
                headers=headers,
            )
            assert saved.status_code == 201, saved.text
            listing = (await client.get(base + "/library")).json()
            assert (
                listing["total"] == 1
                and listing["items"][0]["description"] == "Моя собственная идея"
            )
            assert (
                "caption" not in listing["items"][0] and listing["items"][0]["canonical_url"] == url
            )
            assert (
                await client.post(base + "/library", json={"url": url}, headers=headers)
            ).status_code == 409
            client.cookies.set("__Host-superapp_session", other.secret)
            assert (await client.get(base + "/library")).json()["items"] == []
            denied = await client.post(
                base + "/instagram-hashtags/search",
                json=command,
                headers={**headers, "X-CSRF-Token": csrf_token(other.secret)},
            )
            assert denied.json()["status"] == "owner_only"
            assert denied.json()["items"] == {"popular": [], "recent": []}
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


async def test_offline_preview_remains_repeatable_after_cache_expiry(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from app.trends.hashtag import HashtagSearch
    from instagram_hashtag_fixtures import OfflinePreviewHashtagStore

    now, owner = datetime.now(UTC), uuid4()
    provider = InstagramHashtagTrendProvider(
        OfflinePreviewHashtagStore(isolated_migration_db.sessions), owner_id=owner,
        enabled=True, synthetic=True, transport=hashtag_transport(),
    )
    first = await provider.search(owner, HashtagSearch(hashtag="study", confirm=True), now)
    second = await provider.search(
        owner, HashtagSearch(hashtag="study", confirm=True), now + timedelta(minutes=16)
    )
    assert first["status"] == second["status"] == "ok"
    assert first["requests_sent"] == 3 and second["requests_sent"] == 2
    assert first["synthetic"] and second["synthetic"]
    assert first["live_test"] == second["live_test"] == "not_run"
