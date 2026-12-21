"""Security contracts on fresh PostgreSQL resources, never on user data."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
from typing import cast
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from app.api.browser_connections import get_browser_connections, get_browser_persistence
from app.config import get_settings
from app.identity.security import csrf_token
from app.infrastructure.database import get_session
from app.infrastructure.oauth_local import InMemoryOAuthStateStore
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.infrastructure.persistence.studio_models import StudioNote
from app.main import app
from app.social.application.browser_connections import BrowserSocialConnections
from app.social.application.connection_dtos import ProviderIdentity
from app.social.application.connections import StartSocialConnection
from app.social.models import SocialAccount, SocialConnection
from test_browser_connections_integration import BASIC, INSIGHTS, PrincipalProvider, connect, setup
from test_identity_integration import authenticate
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("process_year", [2000, 2100])
async def test_outbox_dispatch_and_lease_ignore_process_clock_skew(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
    process_year: int,
) -> None:
    from app.workflows import outbox
    from test_decision_refresh_integration import (
        DeterministicProvider,
        assembled,
        decisions,
        refresh_dispatcher,
    )

    db = isolated_migration_db
    await assembled(db)

    class SkewedClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return datetime(process_year, 1, 1, tzinfo=tz)

    class InspectLease(DeterministicProvider):
        async def generate(self, context_json: str, repair_error: str | None = None) -> str:
            async with db.sessions() as session:
                lease_seconds = await session.scalar(
                    text("""SELECT extract(epoch FROM claimed_until - clock_timestamp())
                        FROM outbox_events WHERE event_type='decision.refresh.requested'""")
                )
                assert lease_seconds is not None and 0 < lease_seconds <= 120
            return await super().generate(context_json, repair_error)

    monkeypatch.setattr(outbox, "datetime", SkewedClock)
    provider = InspectLease(db)
    assert await refresh_dispatcher(db, provider).dispatch_once()
    assert len(await decisions(db)) == provider.calls == 1
    async with db.sessions() as session:
        ack_age = await session.scalar(
            text("""SELECT extract(epoch FROM clock_timestamp() - dispatched_at)
                FROM outbox_events WHERE event_type='decision.refresh.requested'""")
        )
        assert ack_age is not None and 0 <= ack_age < 30


async def test_history_keysets_cover_all_equal_timestamps_and_bind_scope(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
):
    db = isolated_migration_db
    service, actor, _, provider, _, issued = await setup(db)
    account = (await connect(service, actor, provider)).social_account_id
    principal = replace(await authenticate(db, issued), social_account_id=account)
    settings = get_settings().model_copy(update={"creator_studio_owner_id": actor.user_id})
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    timestamp = datetime.now(UTC) - timedelta(days=10)
    ids: set[UUID] = set()
    deleted_ids: set[UUID] = set()
    account_b = uuid4()
    async with db.sessions.begin() as session:
        session.add(
            SocialAccount(
                id=account_b,
                creator_id=actor.creator_id,
                platform="instagram",
                external_account_id="synthetic-b",
                raw_payload={},
                fetched_at=timestamp,
            )
        )
        await session.flush()
        for index in range(181):
            identity = uuid4()
            deleted = index >= 121
            (deleted_ids if deleted else ids).add(identity)
            session.add(
                StudioNote(
                    id=identity,
                    creator_id=actor.creator_id,
                    social_account_id=account,
                    note=f"Synthetic history {index}",
                    language="en",
                    created_at=timestamp,
                    deleted_at=timestamp if deleted else None,
                )
            )
        session.add(
            StudioNote(
                creator_id=actor.creator_id,
                social_account_id=account_b,
                note="Other account",
                language="en",
            )
        )
    studio = CreatorStudio(db.sessions)
    observed: list[UUID] = []
    deleted_observed: list[UUID] = []
    cursor = None
    first_cursor = None
    while True:
        page = await studio.history(principal, cursor=cursor)
        observed += [cast(UUID, row["id"]) for row in page["notes"]]
        cursor = page["next_cursor"]
        first_cursor = first_cursor or cursor
        if not cursor:
            break
    deleted_cursor = None
    while True:
        page = await studio.history(principal, deleted_cursor=deleted_cursor)
        deleted_observed += [cast(UUID, row["id"]) for row in page["deleted_notes"]]
        deleted_cursor = page["next_deleted_cursor"]
        if not deleted_cursor:
            break
    assert len(observed) == len(set(observed)) == 121 and set(observed) == ids
    assert len(deleted_observed) == len(set(deleted_observed)) == 60
    assert set(deleted_observed) == deleted_ids
    assert len((await studio.history(principal, search="history 120"))["notes"]) == 1
    assert not (await studio.history(principal, search="%"))["notes"]  # literal, not wildcard
    with pytest.raises(ValueError, match="cursor"):
        await studio.history(replace(principal, social_account_id=account_b), cursor=first_cursor)
    with pytest.raises(ValueError):
        await studio.history(principal, deleted_cursor=first_cursor)
    with pytest.raises(ValueError):
        await studio.history(principal, cursor=first_cursor, search="changed")


async def test_status_and_disconnect_respect_explicit_account_and_owner(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
):
    db = isolated_migration_db
    service, actor, _, provider, persistence, issued = await setup(db)
    first = await connect(service, actor, provider)
    assert first.social_account_id and first.connection_id
    provider_b = PrincipalProvider(
        "synthetic-status-b",
        ProviderIdentity(subject_id="synthetic-status-subject-b", issuer="mock-instagram-app"),
    )
    states = InMemoryOAuthStateStore()
    service_b = BrowserSocialConnections(
        StartSocialConnection(provider_b, states, state_ttl=timedelta(minutes=5)),
        provider_b,
        provider_b,
        states,
        persistence,
        redirect_uri="https://app.test/connect/instagram/callback",
        basic_scope=BASIC,
        insights_scope=INSIGHTS,
    )
    started_b = await service_b.start(actor, add_new=True)
    code_b = parse_qs(urlsplit(provider_b.consent(started_b.state)).query)["code"][0]
    second = await service_b.complete(actor, state=started_b.state, code=code_b)
    account_b = second.social_account_id
    assert account_b and second.connection_id
    foreign_service, foreign_actor, _, foreign_provider, _, _ = await setup(
        db, "foreign-hardening@example.invalid", "foreign-status-account"
    )
    foreign = await connect(foreign_service, foreign_actor, foreign_provider)

    async def sessions():
        async with db.sessions() as session:
            yield session

    app.dependency_overrides[get_session] = sessions
    app.dependency_overrides[get_browser_persistence] = lambda: persistence
    app.dependency_overrides[get_browser_connections] = lambda: service
    monkeypatch.setenv("APP_WEB_ORIGIN", "https://localhost")
    get_settings.cache_clear()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://localhost",
            cookies={"__Host-superapp_session": issued.secret},
        ) as client:
            path = "/api/v1/social-connections/instagram/status"
            a = await client.get(
                path, headers={"X-Social-Account-Id": str(first.social_account_id)}
            )
            b = await client.get(path, headers={"X-Social-Account-Id": str(account_b)})
            assert a.status_code == b.status_code == 200
            assert a.json()["social_account_id"] == str(first.social_account_id)
            assert b.json()["social_account_id"] == str(account_b)
            assert b.json()["connection_id"] == str(second.connection_id)
            for requested in (foreign.social_account_id, uuid4()):
                assert (
                    await client.get(path, headers={"X-Social-Account-Id": str(requested)})
                ).status_code == 404
            assert (await client.get(path)).status_code == 404
            disconnect = f"/api/v1/social-connections/instagram/{first.connection_id}/disconnect"
            rejected = await client.post(
                disconnect,
                headers={
                    "Origin": "https://localhost",
                    "X-CSRF-Token": csrf_token(issued.secret),
                    "X-Social-Account-Id": str(account_b),
                },
            )
            assert rejected.status_code == 400
            # Disconnecting B (including a replay) never retires A's credential.
            headers = {
                "Origin": "https://localhost",
                "X-CSRF-Token": csrf_token(issued.secret),
                "X-Social-Account-Id": str(account_b),
            }
            disconnected = await client.post(
                f"/api/v1/social-connections/instagram/{second.connection_id}/disconnect",
                headers=headers,
            )
            replay = await client.post(
                f"/api/v1/social-connections/instagram/{second.connection_id}/disconnect",
                headers=headers,
            )
            assert disconnected.status_code == replay.status_code == 200
            assert (
                disconnected.json()["authorization_generation"]
                == replay.json()["authorization_generation"]
            )
            # Reconnect A stays bound to the account captured before the callback.
            reconnect = await client.post(
                "/api/v1/social-connections/instagram/start",
                headers={**headers, "X-Social-Account-Id": str(first.social_account_id)},
            )
            assert reconnect.status_code == 200
            state = parse_qs(urlsplit(str(reconnect.json()["authorization_url"])).query)["state"][0]
            code = parse_qs(urlsplit(provider.consent(state)).query)["code"][0]
            completed = await client.post(
                "/api/v1/social-connections/instagram/complete",
                headers=headers,
                json={"state": state, "code": code},
            )
            assert completed.status_code == 200
            assert completed.json()["social_account_id"] == str(first.social_account_id)
        async with db.sessions() as session:
            connection = await session.scalar(
                select(SocialConnection).where(SocialConnection.id == first.connection_id)
            )
            assert connection is not None and connection.access_token_secret_ref is not None
            connection_b = await session.get(SocialConnection, second.connection_id)
            assert connection_b is not None and connection_b.access_token_secret_ref is None
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()
