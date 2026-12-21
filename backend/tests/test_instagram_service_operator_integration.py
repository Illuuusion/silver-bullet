"""Disposable PostgreSQL: atomic redemption, durable vault, restart and user isolation."""

import asyncio
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import text

from app.api.instagram_service_operator import create_operator_app
from app.infrastructure.instagram_service_auth import FacebookServiceAuth, ServiceAuthError
from app.infrastructure.instagram_service_operator import InstagramServiceOperator
from app.infrastructure.persistence.instagram_hashtags import SqlHashtagStore
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from test_instagram_hashtag_trends import NOW
from test_instagram_service_operator import (
    COOKIE,
    ORIGIN,
    PASSWORD,
    PREFIX,
    Harness,
    allow_owner_test,
)
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_atomic_cross_process_consume_and_expiry(
    isolated_migration_db: MigrationDatabase,
) -> None:
    sessions = isolated_migration_db.sessions
    store = SqlHashtagStore(sessions)
    await store.cache("service-oauth:one-shot", {"fixture": True}, NOW + timedelta(minutes=10))
    results = await asyncio.gather(
        *(SqlHashtagStore(sessions).consume("service-oauth:one-shot", NOW) for _ in range(8))
    )
    assert results.count({"fixture": True}) == 1 and results.count(None) == 7
    await store.cache("service-oauth:expired", {"fixture": True}, NOW)
    assert await store.consume("service-oauth:expired", NOW) is None


@pytest.mark.parametrize("owner_test", [False, True])
async def test_browser_to_postgres_vault_restart_and_no_user_session(
    isolated_migration_db: MigrationDatabase,
    owner_test: bool,
) -> None:
    import base64
    import os

    h = Harness()
    if owner_test:
        allow_owner_test(h.config)
    store = SqlHashtagStore(isolated_migration_db.sessions)
    key = base64.urlsafe_b64encode(os.urandom(32)).decode()
    vault = PostgresEncryptedTokenVault(key, isolated_migration_db.sessions)
    auth = FacebookServiceAuth(h.config, store, vault, transport=httpx.MockTransport(h.meta))
    app = create_operator_app(h.config, InstagramServiceOperator(auth, store), clock=lambda: NOW)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
        auth=("operator", PASSWORD),
        headers={"Origin": ORIGIN},
    ) as client:
        await client.get(PREFIX)
        started = await client.post(PREFIX + "/start", data={"csrf": client.cookies[COOKIE]})
        state = parse_qs(urlsplit(started.headers["location"]).query)["state"][0]

        async def redeem() -> httpx.Response:
            return await client.get(
                PREFIX + "/callback", params={"state": state, "code": "synthetic-code"}
            )

        replies = await asyncio.gather(redeem(), redeem())
        assert sum(r.headers["location"].endswith("connected") for r in replies) == 1
        assert all(
            r.headers["location"].endswith(("connected", "operation_in_progress", "invalid_state"))
            for r in replies
        )
        assert len(h.calls) == 6
        assert all(
            r.url.path.rsplit("/", 1)[-1] in {"access_token", "debug_token", h.config.page_id}
            for r in h.calls
        )
        replay = await redeem()
        assert replay.headers["location"].endswith("invalid_state") and len(h.calls) == 6
    metadata = await store.cached(auth.key, NOW)
    assert metadata
    ref = metadata["vault_reference"]
    assert await vault.retrieve(ref) == "synthetic-service-secret"
    async with isolated_migration_db.sessions() as session:
        for table in (
            "users",
            "user_sessions",
            "auth_identities",
            "social_connections",
            "social_accounts",
            "outbox_events",
        ):
            assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 0
        ciphertext: Any = await session.scalar(
            text("SELECT ciphertext FROM vault_secrets WHERE deleted_at IS NULL")
        )
        assert b"synthetic-service-secret" not in ciphertext
    restarted = FacebookServiceAuth(
        h.config,
        SqlHashtagStore(isolated_migration_db.sessions),
        PostgresEncryptedTokenVault(key, isolated_migration_db.sessions),
        transport=httpx.MockTransport(h.meta),
    )
    assert (await restarted.check(NOW)).get_secret_value() == "synthetic-service-secret"
    h.failure = "revoked"
    await store.cache(
        "fresh:test", {"catalog_namespace": h.config.namespace}, NOW + timedelta(days=1)
    )
    with pytest.raises(ServiceAuthError, match="access_revoked"):
        await InstagramServiceOperator(restarted, store).check(NOW)
    assert await vault.retrieve(ref) is None
    assert await store.cached("fresh:test", NOW) is None
    assert (await restarted.status(NOW))["state"] == "access_revoked"


async def test_browser_state_does_not_work_in_cli(isolated_migration_db: MigrationDatabase) -> None:
    h = Harness()
    auth = FacebookServiceAuth(
        h.config,
        SqlHashtagStore(isolated_migration_db.sessions),
        h.vault,
        transport=httpx.MockTransport(h.meta),
    )
    state = parse_qs(urlsplit(await auth.start(NOW, "browser-binding")).query)["state"][0]
    with pytest.raises(ServiceAuthError, match="invalid_state"):
        await auth.connect(state, SecretStr("synthetic-code"), NOW)
    assert not h.calls and not h.vault.secrets


async def test_cross_site_return_csrf_cookie_replay_and_expiry_in_postgres(
    isolated_migration_db: MigrationDatabase,
) -> None:
    h = Harness()
    allow_owner_test(h.config)
    store = SqlHashtagStore(isolated_migration_db.sessions)
    auth = FacebookServiceAuth(h.config, store, h.vault, transport=httpx.MockTransport(h.meta))
    app = create_operator_app(h.config, InstagramServiceOperator(auth, store), clock=lambda: h.now)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, auth=("operator", PASSWORD)
    ) as client:
        await client.get(PREFIX)
        csrf = client.cookies[COOKIE]
        rejected = await client.post(
            PREFIX + "/start", data={"csrf": csrf}, headers={"Origin": "https://evil.test"}
        )
        assert rejected.status_code == 403 and not h.calls

        async def start() -> str:
            response = await client.post(
                PREFIX + "/start", data={"csrf": csrf}, headers={"Origin": ORIGIN}
            )
            assert response.status_code == 303
            return parse_qs(urlsplit(response.headers["location"]).query)["state"][0]

        async def callback(state: str, *, wrong_cookie: bool = False) -> httpx.Response:
            headers = {"Sec-Fetch-Site": "cross-site"}
            if wrong_cookie:
                headers["Cookie"] = COOKIE + "=" + "x" * 43
            return await client.get(
                PREFIX + "/callback",
                params={"state": state, "code": "synthetic-code"},
                headers=headers,
            )

        state = await start()
        assert (await callback(state, wrong_cookie=True)).status_code == 403
        assert not h.calls
        returned = await callback(state)
        assert returned.status_code == 303 and len(h.calls) == 6
        page = await client.get(
            returned.headers["location"], headers={"Sec-Fetch-Site": "cross-site"}
        )
        assert page.status_code == 200 and "Подключено" in page.text
        assert (await callback(state)).headers["location"].endswith("invalid_state")
        expired = await start()
        h.now += timedelta(minutes=10)
        assert (await callback(expired)).headers["location"].endswith("invalid_state")
        assert len(h.calls) == 6
    async with isolated_migration_db.sessions() as session:
        for table in ("users", "social_connections", "content_items", "outbox_events"):
            assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 0
