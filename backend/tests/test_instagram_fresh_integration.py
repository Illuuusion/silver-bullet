"""Disposable PostgreSQL only: cross-process budget, TTL, vault and revocation."""

import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.infrastructure.persistence.instagram_hashtags import SqlHashtagStore
from test_instagram_hashtag_trends import NOW
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_atomic_budget_restart_sliding_window_and_ttl(
    isolated_migration_db: MigrationDatabase,
) -> None:
    store = SqlHashtagStore(isolated_migration_db.sessions)
    account = str(uuid4())
    outcomes = await asyncio.gather(
        *(store.reserve_refresh(account, "study", NOW) for _ in range(12))
    )
    assert outcomes.count("reserved") == 1
    assert outcomes.count("refresh_in_progress") == 11
    restarted = SqlHashtagStore(isolated_migration_db.sessions)
    for index in range(5):
        assert await restarted.reserve_refresh(account, f"tag{index}", NOW) == "reserved"
    assert await restarted.reserve_refresh(account, "another", NOW) == "rate_limit"
    for index in range(24):
        at = NOW + timedelta(hours=2 + index // 6)
        assert await restarted.reserve_refresh(account, f"more{index}", at) == "reserved"
    assert (
        await restarted.reserve_refresh(account, "over30", NOW + timedelta(days=1))
        == "hashtag_limit"
    )
    # Re-reading an old tag renews its own rolling seven-day reservation.
    assert await restarted.reserve_refresh(account, "study", NOW + timedelta(days=6)) == "reserved"
    assert (
        await restarted.reserve_refresh(account, "over30", NOW + timedelta(days=7, hours=10))
        == "reserved"
    )
    await store.cache(
        "fresh:test:False:study",
        {"catalog_namespace": "test", "items": ["fixture"]},
        NOW + timedelta(hours=24),
    )
    await store.cache("fresh:unrelated", {"catalog_namespace": "other"}, NOW + timedelta(hours=24))
    assert await store.cached("fresh:test:False:study", NOW + timedelta(hours=24)) is None
    await store.purge_fresh(NOW + timedelta(hours=24), "test")
    async with isolated_migration_db.sessions() as session:
        assert (
            await session.scalar(
                text(
                    "SELECT count(*) FROM trend_requests "
                    "WHERE response->>'catalog_namespace'='test'"
                )
            )
            == 0
        )
    assert await store.cached("fresh:unrelated", NOW)


async def test_probe_history_also_counts_and_revocation_is_scoped(
    isolated_migration_db: MigrationDatabase,
) -> None:
    store = SqlHashtagStore(isolated_migration_db.sessions)
    account = str(uuid4())
    await store.cache(
        "ledger:" + account,
        {"tags": {f"tag{i}": NOW.isoformat() for i in range(30)}},
        NOW + timedelta(days=8),
    )
    assert await store.reserve_refresh(account, "newtag", NOW) == "hashtag_limit"
    assert await store.reserve_refresh(account, "tag0", NOW) == "reserved"
    await store.cache("one", {"catalog_namespace": "revoked"}, NOW + timedelta(days=1))
    await store.cache("two", {"catalog_namespace": "synthetic"}, NOW + timedelta(days=1))
    await store.purge_fresh(NOW, "revoked", revoke=True)
    assert await store.cached("one", NOW) is None
    assert await store.cached("two", NOW)


async def test_service_credential_is_encrypted_and_revoked_in_existing_vault(
    isolated_migration_db: MigrationDatabase,
) -> None:
    import base64
    import os
    from urllib.parse import parse_qs, urlsplit

    import httpx
    from pydantic import SecretStr

    from app.infrastructure.instagram_service_auth import FacebookServiceAuth, ServiceAuthError
    from app.infrastructure.token_vault import PostgresEncryptedTokenVault
    from test_instagram_fresh import config, debug

    revoked = False

    def handle(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("debug_token"):
            return httpx.Response(
                200,
                json={
                    "data": debug(
                        is_valid=not revoked,
                        **({"error": {"code": 190, "error_subcode": 458}} if revoked else {}),
                    )
                },
            )
        if req.url.path.endswith(config().page_id):
            return httpx.Response(
                200,
                json={
                    "id": config().page_id,
                    "instagram_business_account": {"id": config().ig_user_id},
                },
            )
        return httpx.Response(200, json={"access_token": "offline-service-secret"})

    store = SqlHashtagStore(isolated_migration_db.sessions)
    vault = PostgresEncryptedTokenVault(
        base64.urlsafe_b64encode(os.urandom(32)).decode(), isolated_migration_db.sessions
    )
    auth = FacebookServiceAuth(config(), store, vault, transport=httpx.MockTransport(handle))
    state = parse_qs(urlsplit(await auth.start(NOW)).query)["state"][0]
    await auth.connect(state, SecretStr("offline-code"), NOW)
    metadata = await store.cached(auth.key, NOW)
    assert metadata and "offline-service-secret" not in str(metadata)
    reference = metadata["vault_reference"]
    assert await vault.retrieve(reference) == "offline-service-secret"
    async with isolated_migration_db.sessions() as session:
        ciphertext = await session.scalar(
            text("SELECT ciphertext FROM vault_secrets WHERE id=:id"), {"id": UUID(reference)}
        )
        assert ciphertext and b"offline-service-secret" not in ciphertext
    revoked = True
    with pytest.raises(ServiceAuthError, match="access_revoked"):
        await auth.check(NOW)
    assert await vault.retrieve(reference) is None
