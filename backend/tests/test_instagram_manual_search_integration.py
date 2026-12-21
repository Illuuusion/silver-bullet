"""Real session, CSRF, SQL quotas and lock fences in a disposable database only."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.identity.security import csrf_token
from app.infrastructure.database import get_session
from app.infrastructure.instagram_hashtag_trends import InstagramHashtagTrendProvider
from app.infrastructure.instagram_manual_search import ManualInstagramSearch
from app.infrastructure.instagram_service_auth import FacebookServiceAuth, inspect_token
from app.infrastructure.persistence.instagram_hashtags import SqlHashtagStore
from app.infrastructure.trend_providers import manual_instagram_search
from app.main import app
from instagram_fresh_fixtures import transport
from test_identity_integration import signup
from test_instagram_fresh import Vault, config, debug
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("operator", [False, True])
async def test_manual_api_session_csrf_allowlist_cache_and_policy_revocation(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch, operator: bool
) -> None:
    db = isolated_migration_db
    issued = await signup(db)
    other = await signup(db, "other-manual@example.com")
    settings = config()
    settings.manual_search_enabled = True
    settings.manual_search_user_ids = frozenset({issued.session.user_id})
    if operator:
        settings.policy_approved = False
        settings.manual_search_enabled = False
        settings.owner_test_enabled = True
        settings.meta_app_role_confirmed = True
        settings.meta_development_access_confirmed = True
        settings.owner_test_terms_approved = True
        settings.operator_search_enabled = True
        settings.operator_search_user_ids = frozenset({issued.session.user_id})
    store, vault, now = SqlHashtagStore(db.sessions), Vault(), datetime.now(UTC)
    ref = await vault.store("synthetic-server-token")
    metadata = inspect_token(
        debug(
            expires_at=int((now + timedelta(days=30)).timestamp()),
            data_access_expires_at=int((now + timedelta(days=60)).timestamp()),
        ),
        settings.app_id,
        now,
    )
    await store.cache(
        "service:" + settings.namespace,
        {**metadata, "vault_reference": ref},
        now + timedelta(days=30),
    )
    calls: list[httpx.Request] = []
    adapter = InstagramHashtagTrendProvider(
        store, synthetic=True, transport=transport(now, calls), service_config=settings
    )
    service = ManualInstagramSearch(
        settings, store, adapter, FacebookServiceAuth(settings, store, vault)
    )
    monkeypatch.setenv("APP_WEB_ORIGIN", "https://localhost")
    get_settings.cache_clear()

    async def session_dependency() -> AsyncGenerator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    app.dependency_overrides[get_session] = session_dependency
    app.dependency_overrides[manual_instagram_search] = lambda: service
    path = "/api/v1/workspace/trends/instagram-search"
    body = {"hashtag": "#Study", "confirm": True}
    headers = {"Origin": "https://localhost", "X-CSRF-Token": csrf_token(issued.secret)}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://localhost"
        ) as client:
            assert (await client.get(path)).status_code == 401
            client.cookies.set("__Host-superapp_session", issued.secret)
            status = await client.get(path)
            assert status.status_code == 200 and status.json()["can_search"] and not calls
            assert status.headers["cache-control"] == "private, no-store"
            assert (await client.post(path, json=body)).status_code == 403
            assert (
                await client.post(
                    path, json=body, headers={**headers, "Origin": "https://else.invalid"}
                )
            ).status_code == 403
            assert (
                await client.post(path, json={**body, "confirm": False}, headers=headers)
            ).status_code == 422
            assert not calls
            response = await client.post(path, json=body, headers=headers)
            assert response.status_code == 200 and len(response.json()["items"]) == 2
            assert "synthetic-server-token" not in response.text and len(calls) == 2
            assert (await client.post(path, json=body, headers=headers)).json()["cache_hit"]
            client.cookies.set("__Host-superapp_session", other.secret)
            denied = await client.post(
                path, json=body, headers={**headers, "X-CSRF-Token": csrf_token(other.secret)}
            )
            assert denied.json()["status"] == ("operator_only" if operator else "team_only")
            assert denied.json()["items"] == []
            client.cookies.set("__Host-superapp_session", issued.secret)
            settings.policy_approved = False
            settings.operator_search_enabled = False
            disabled = await client.post(path, json=body, headers=headers)
            assert (
                disabled.json()["status"] == "public_content_disabled"
                and not disabled.json()["items"]
            )
            assert len(calls) == 2
            async with db.sessions() as session:
                assert await session.scalar(text("SELECT count(*) FROM outbox_events")) == 0
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


async def test_service_lock_serializes_with_operator_and_releases_after_failure(
    isolated_migration_db: MigrationDatabase,
) -> None:
    store = SqlHashtagStore(isolated_migration_db.sessions)
    async with store.service_operation("test") as acquired:
        assert acquired
        async with store.service_operation("test") as second:
            assert not second
    with pytest.raises(RuntimeError):
        async with store.service_operation("test") as acquired:
            assert acquired
            raise RuntimeError("interrupted command")
    async with store.service_operation("test") as acquired:
        assert acquired
