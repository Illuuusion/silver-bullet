"""Real encrypted vault and existing connections, exclusively in disposable PostgreSQL."""

import argparse
import base64
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from app.creators.models import Creator
from app.infrastructure.instagram_hashtag_trends import InstagramHashtagTrendProvider
from app.infrastructure.instagram_service_auth import FacebookServiceAuth, ServiceAuthError
from app.infrastructure.instagram_service_operator import InstagramServiceOperator
from app.infrastructure.persistence.instagram_hashtags import SqlHashtagStore
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.operations import instagram_fresh as cli
from app.social.models import (
    SocialAccount,
    SocialConnection,
    SocialConnectionStatus,
    SocialPlatform,
)
from test_instagram_fresh import config
from test_instagram_hashtag_trends import NOW
from test_instagram_service_token_safety import FAILURES, debug_metadata, diagnostic_response
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def snapshot(db: MigrationDatabase, table: str) -> list[Any]:
    async with db.sessions() as session:
        return list(await session.scalars(text(f"SELECT to_jsonb(t) FROM {table} t ORDER BY id")))


async def seed_existing_connection(
    db: MigrationDatabase, vault: PostgresEncryptedTokenVault
) -> str:
    reference = await vault.store("synthetic-existing-user-credential")
    creator_id, account_id = uuid4(), uuid4()
    async with db.sessions.begin() as session:
        session.add(Creator(id=creator_id, display_name="Offline existing connection"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=NOW,
            )
        )
        await session.flush()
        session.add(
            SocialConnection(
                creator_id=creator_id,
                social_account_id=account_id,
                provider=SocialPlatform.INSTAGRAM,
                status=SocialConnectionStatus.ACTIVE,
                access_token_secret_ref=reference,
                granted_scopes=["instagram_business_basic"],
                authorization_generation=1,
            )
        )
    return reference


async def test_diagnostic_failures_preserve_ciphertext_and_existing_connections(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    store = SqlHashtagStore(db.sessions)
    key = base64.urlsafe_b64encode(os.urandom(32)).decode()
    vault = PostgresEncryptedTokenVault(key, db.sessions)
    unrelated = await seed_existing_connection(db, vault)
    tables = (
        "creators",
        "social_accounts",
        "social_connections",
        "users",
        "auth_identities",
        "user_sessions",
        "outbox_events",
    )
    originals = {table: await snapshot(db, table) for table in tables}
    for failure, reason, state, deleted in FAILURES:
        reference = await vault.store("synthetic-service-secret")
        auth = FacebookServiceAuth(
            config(),
            store,
            vault,
            transport=httpx.MockTransport(
                lambda req, failure=failure: diagnostic_response(failure, req)
            ),
        )
        await store.cache(
            auth.key, {**debug_metadata(), "vault_reference": reference}, NOW + timedelta(days=90)
        )
        await store.cache(
            "safety:catalog", {"catalog_namespace": auth.config.namespace}, NOW + timedelta(days=90)
        )
        before = await snapshot(db, "vault_secrets")
        with pytest.raises(ServiceAuthError, match="^" + reason + "$"):
            await InstagramServiceOperator(auth, store).check(NOW)
        after = await snapshot(db, "vault_secrets")
        if deleted:
            for old, current in zip(before, after, strict=True):
                if current["id"] == reference:
                    assert current["deleted_at"] is not None and old["deleted_at"] is None
                    assert {**current, "deleted_at": None, "updated_at": old["updated_at"]} == old
                else:
                    assert current == old
        else:
            assert after == before, failure
            assert await vault.retrieve(reference) == "synthetic-service-secret"
        assert (await store.cached("safety:catalog", NOW) is None) is deleted
        assert (await auth.status(NOW))["state"] == state
        assert await vault.retrieve(unrelated) == "synthetic-existing-user-credential"
        assert {table: await snapshot(db, table) for table in tables} == originals
    # A wrong encryption key is a diagnostic failure, not proof of access revocation.
    reference = await vault.store("synthetic-service-secret")
    auth = FacebookServiceAuth(
        config(),
        store,
        PostgresEncryptedTokenVault(base64.urlsafe_b64encode(os.urandom(32)).decode(), db.sessions),
    )
    await store.cache(
        auth.key, {**debug_metadata(), "vault_reference": reference}, NOW + timedelta(days=90)
    )
    before = await snapshot(db, "vault_secrets")
    with pytest.raises(ServiceAuthError, match="vault_unavailable"):
        await auth.check(NOW)
    assert await snapshot(db, "vault_secrets") == before
    assert await vault.retrieve(reference) == "synthetic-service-secret"


@pytest.mark.parametrize("stage", ["diagnostic", "recent_media"])
async def test_actual_refresh_preserves_vault_and_propagates_failure(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stage: str,
) -> None:
    db = isolated_migration_db
    settings = config()
    # CLI requires a key even when all HTTP is intercepted.
    from pydantic import SecretStr

    settings.vault_key = SecretStr(base64.urlsafe_b64encode(os.urandom(32)).decode())
    vault = PostgresEncryptedTokenVault(settings.vault_key.get_secret_value(), db.sessions)
    unrelated = await seed_existing_connection(db, vault)
    connections = await snapshot(db, "social_connections")
    accounts = await snapshot(db, "social_accounts")
    store = SqlHashtagStore(db.sessions)
    cases = [
        ("429", "meta_rate_limit"),
        ("500", "meta_unavailable"),
        ("503", "meta_unavailable"),
        ("transient", "meta_unavailable"),
        ("190", "reconnect_required"),
        ("463", "token_expired"),
        ("458", "access_revoked"),
        ("permissions", "permissions_denied"),
        ("malformed", "invalid_response"),
    ]
    for index, (failure, reason) in enumerate(cases):
        now = NOW + timedelta(hours=index * 2)
        calls: list[httpx.Request] = []

        def handle(
            req: httpx.Request,
            failure: str = failure,
            calls: list[httpx.Request] = calls,
        ) -> httpx.Response:
            calls.append(req)
            endpoint = req.url.path.rsplit("/", 1)[-1]
            if stage == "diagnostic":
                return diagnostic_response("page_" + failure, req)
            if endpoint in {"debug_token", settings.page_id}:
                return diagnostic_response("", req)
            if endpoint == "ig_hashtag_search":
                return httpx.Response(200, json={"data": [{"id": "99"}]})
            assert endpoint == "recent_media"
            if failure == "permissions":
                return httpx.Response(403, json={"error": {"code": 10}})
            return diagnostic_response(failure, req)

        transport = httpx.MockTransport(handle)
        auth = FacebookServiceAuth(settings, store, vault, transport=transport)
        reference = await vault.store("synthetic-service-secret")
        await store.cache(
            auth.key,
            {
                **debug_metadata(),
                "checked_at": now.isoformat(),
                "vault_reference": reference,
            },
            now + timedelta(days=90),
        )
        before = await snapshot(db, "vault_secrets")

        def auth_factory(
            *_args: Any, saved_auth: FacebookServiceAuth = auth
        ) -> FacebookServiceAuth:
            return saved_auth

        def now_factory(*_args: Any, saved_now: datetime = now) -> datetime:
            return saved_now

        def adapter_factory(
            *_args: Any,
            offline_transport: httpx.MockTransport = transport,
            **_kwargs: Any,
        ) -> InstagramHashtagTrendProvider:
            adapter = InstagramHashtagTrendProvider(store, service_config=settings)
            # Exercise the real CLI namespace with HTTP forcibly intercepted in this test.
            adapter.transport = offline_transport
            return adapter

        monkeypatch.setattr(cli, "ServiceSettings", lambda: settings)
        monkeypatch.setattr(cli, "SessionLocal", db.sessions)
        monkeypatch.setattr(cli, "FacebookServiceAuth", auth_factory)
        monkeypatch.setattr(cli, "datetime", SimpleNamespace(now=now_factory))
        monkeypatch.setattr(cli, "InstagramHashtagTrendProvider", adapter_factory)
        args = argparse.Namespace(action="refresh", scheduled=False, tag="study", category="study")
        if stage == "diagnostic":
            with pytest.raises(ServiceAuthError, match="^" + reason + "$"):
                await cli.run(args)
            assert len(calls) == 2
            assert capsys.readouterr().out == ""
        else:
            with pytest.raises(ServiceAuthError, match="^" + reason + "$"):
                await cli.run(args)
            assert reason in capsys.readouterr().out
            assert len(calls) in {3, 4}  # The seven-day hashtag ID cache avoids repeat search.
        if reason == "access_revoked":
            assert await vault.retrieve(reference) is None
        else:
            assert await snapshot(db, "vault_secrets") == before
            assert await vault.retrieve(reference) == "synthetic-service-secret"
        assert await vault.retrieve(unrelated) == "synthetic-existing-user-credential"
        assert await snapshot(db, "social_connections") == connections
        assert await snapshot(db, "social_accounts") == accounts
