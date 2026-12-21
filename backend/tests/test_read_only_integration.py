"""Only synthetic data in a per-test disposable database; no provider/media services."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.browser_connections import get_browser_persistence
from app.api.routes.account_center import get_account_avatar
from app.api.routes.workspace import get_drafts, get_reel_thumbnail, get_workspace
from app.config import get_settings
from app.content.models import ContentItem, ContentKind, ContentMediaAsset, MetricSnapshot
from app.identity.application import IdentityService
from app.identity.models import UserSession
from app.identity.security import csrf_token
from app.infrastructure.account_avatar import ReadAccountAvatar
from app.infrastructure.database import get_session
from app.infrastructure.persistence.browser_connections import (
    SqlAlchemyBrowserConnectionPersistence,
)
from app.infrastructure.persistence.creator_drafts import CreatorDrafts
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.infrastructure.persistence.creator_workspace import GetCreatorWorkspace
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.persistence.studio_models import ScriptRevision, StudioJob, StudioNote
from app.infrastructure.pilot_insights import ReadPilotInsights
from app.infrastructure.read_only import begin_transaction, session_revocation
from app.infrastructure.read_only_media import LocalImageSnapshot
from app.infrastructure.reel_thumbnails import ReadReelThumbnail
from app.infrastructure.temporal import get_temporal_client
from app.main import app, lifespan
from app.social.models import ProviderPayload, SocialAccount
from app.workflows.outbox import ContentPageSyncOutboxDispatcher
from session_revocation_database import install, uninstall
from test_creator_studio import script
from test_identity_integration import authenticate, signup, uow
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def inventory(db: MigrationDatabase) -> dict[str, str]:
    async with db.sessions() as session:
        names = await session.scalars(
            text("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename")
        )
        result: dict[str, str] = {}
        for name in names:
            rows = await session.scalars(text(f'SELECT to_jsonb(t)::text FROM "{name}" t'))
            result[name] = sha256("\n".join(sorted(rows)).encode()).hexdigest()
        return result


async def test_read_only_authorization_transactions_and_retained_events(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = isolated_migration_db
    issued = await signup(db)
    async with uow(db) as transaction:
        service = IdentityService(transaction.identities)
        expired = await service.issue_session(
            issued.session.user_id, datetime.now(UTC) - timedelta(days=30)
        )
        second = await service.issue_session(issued.session.user_id)
        await transaction.commit()
    foreign = await signup(db, "b@example.com")
    principal, other = await authenticate(db, issued), await authenticate(db, foreign)
    account_a, account_b, account_foreign = uuid4(), uuid4(), uuid4()
    notes = [uuid4() for _ in range(53)]
    note_b, foreign_note = uuid4(), uuid4()
    now = datetime.now(UTC)
    photo = b"\xff\xd8\xffsynthetic-offline-image"
    digest = sha256(photo).hexdigest()
    avatar_key = f"avatars/{account_a}/{digest}"
    cover_key = "content/synthetic/cover"
    cover_id = uuid4()
    for key in (avatar_key, cover_key):
        (tmp_path / sha256(key.encode()).hexdigest()).write_bytes(photo)
    async with db.sessions.begin() as session:
        for account, creator in [
            (account_a, principal.creator.id),
            (account_b, principal.creator.id),
            (account_foreign, other.creator.id),
        ]:
            session.add(
                SocialAccount(
                    id=account,
                    creator_id=creator,
                    platform="instagram",
                    external_account_id=str(account),
                    raw_payload={
                        "_avatar_cache": {
                            "storage_key": avatar_key,
                            "sha256": digest,
                            "byte_size": len(photo),
                            "content_type": "image/jpeg",
                            "cached_at": "2000-01-01T00:00:00+00:00",
                            "source_hash": None,
                            "generation": None,
                        }
                    }
                    if account == account_a
                    else {},
                    fetched_at=now,
                )
            )
        await session.flush()
        for account, creator, note in [
            (account_a, principal.creator.id, note) for note in notes
        ] + [
            (account_b, principal.creator.id, note_b),
            (account_foreign, other.creator.id, foreign_note),
        ]:
            session.add(
                StudioNote(
                    id=note,
                    creator_id=creator,
                    social_account_id=account,
                    note=str(note),
                    language="ru",
                )
            )
        await session.flush()
        for version in (1, 2):
            job = StudioJob(
                creator_id=principal.creator.id,
                social_account_id=account_a,
                user_id=issued.session.user_id,
                session_id=issued.session.id,
                command_id=uuid4(),
                kind="script",
                target_id=notes[0],
                state="completed",
                request={},
            )
            session.add(job)
            await session.flush()
            session.add(
                ScriptRevision(
                    creator_id=principal.creator.id,
                    note_id=notes[0],
                    job_id=job.id,
                    version=version,
                    script=script().model_dump(mode="json"),
                    context={"note": "Synthetic saved note"},
                    provenance={"model": "synthetic"},
                )
            )
        for account in (account_a, account_b, account_foreign):
            content = ContentItem(
                id=cover_id if account == account_a else uuid4(),
                social_account_id=account,
                platform="instagram",
                external_content_id=str(account),
                kind=ContentKind.SHORT_VIDEO,
                caption=str(account),
                raw_payload={},
                fetched_at=now,
            )
            session.add(content)
            await session.flush()
            if account == account_a:
                session.add(
                    ContentMediaAsset(
                        content_item_id=content.id,
                        media_kind="image",
                        acquisition_state="stored",
                        storage_key=cover_key,
                        content_type="image/jpeg",
                        byte_size=len(photo),
                        sha256=digest,
                        preview_source="provider_thumbnail",
                    )
                )
            payload = ProviderPayload(
                platform="instagram",
                resource_type="metrics",
                external_id=str(account),
                social_account_id=account,
                content_item_id=content.id,
                payload_sha256="a" * 64,
                payload={},
                fetched_at=now,
            )
            session.add(payload)
            await session.flush()
            session.add(
                MetricSnapshot(
                    content_item_id=content.id,
                    provider_payload_id=payload.id,
                    metric_name="views",
                    metric_value=Decimal(100 if account == account_a else 200),
                    observed_at=now,
                    fetched_at=now,
                )
            )
        for n in range(28):
            session.add(
                OutboxEvent(
                    event_type="media.video_measurement.requested",
                    aggregate_id=uuid4(),
                    payload={"synthetic_retained": True},
                    deduplication_key=f"retained-{n}",
                )
            )
        await session.execute(
            text(
                "INSERT INTO pilot_access(user_id,handle,invite_digest,expires_at,redeemed_at) "
                "VALUES (:user,'synthetic-owner',:digest,:expires,:now)"
            ),
            {
                "user": issued.session.user_id,
                "digest": "x" * 64,
                "expires": now + timedelta(days=1),
                "now": now,
            },
        )
    revocation_engine, reader, revoker = await install(db, issued.session.user_id)
    revocation_sessions = async_sessionmaker(revocation_engine, expire_on_commit=False)
    for key, value in {
        "APP_ENVIRONMENT": "real-user-pilot",
        "APP_REAL_USER_PILOT_ENABLED": "true",
        "APP_READ_ONLY_ENABLED": "true",
        "APP_REAL_USER_PILOT_RATE_KEY": "r" * 43,
        "APP_CREATOR_STUDIO_OWNER_ID": str(issued.session.user_id),
        "APP_LLM_PROVIDER": "disabled",
        "APP_DEVELOPMENT_AUTH_ENABLED": "false",
        "APP_WEB_ORIGIN": "https://localhost:18573",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    # Same transaction hook as the production engine, on this disposable database.
    event.listen(db.engine.sync_engine, "begin", begin_transaction)
    event.listen(revocation_engine.sync_engine, "begin", begin_transaction)
    statements: list[str] = []

    def capture(
        _conn: object,
        _cursor: object,
        statement: str,
        _params: object,
        _context: object,
        _many: object,
    ) -> None:
        statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", capture)

    async def session_dependency() -> AsyncGenerator[AsyncSession]:
        async with revocation_sessions() as session:
            yield session

    app.dependency_overrides[get_session] = session_dependency
    app.dependency_overrides[get_browser_persistence] = lambda: (
        SqlAlchemyBrowserConnectionPersistence(
            None, basic_scope="basic", insights_scope="insights", sessions=db.sessions
        )
    )
    app.dependency_overrides[get_workspace] = lambda: GetCreatorWorkspace(
        basic_scope="basic", insights_scope="insights", sessions=db.sessions
    )
    app.dependency_overrides[get_drafts] = lambda: CreatorDrafts(db.sessions)
    app.dependency_overrides[get_reel_thumbnail] = lambda: ReadReelThumbnail(
        LocalImageSnapshot(tmp_path), revocation_sessions
    )
    app.dependency_overrides[get_account_avatar] = lambda: ReadAccountAvatar(
        revocation_sessions, storage=LocalImageSnapshot(tmp_path)
    )
    monkeypatch.setattr(
        ReadAccountAvatar, "_refresh", AsyncMock(side_effect=AssertionError("No refresh"))
    )
    monkeypatch.setattr(
        "app.api.routes.creator_studio.CreatorStudio", lambda: CreatorStudio(db.sessions)
    )
    monkeypatch.setattr(
        "app.infrastructure.pilot_insights.ReadPilotInsights",
        lambda: ReadPilotInsights(db.sessions),
    )
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.ReadPilotInsights",
        lambda _sessions=db.sessions: ReadPilotInsights(db.sessions),
    )
    launcher = AsyncMock()
    dispatcher = ContentPageSyncOutboxDispatcher(launcher, session_factory=db.sessions)
    headers = {"X-Social-Account-Id": str(account_a)}
    try:
        before = await inventory(db)
        async with (
            AsyncClient(
                transport=ASGITransport(app=app, client=("127.0.0.1", 1)),
                base_url="https://localhost:18573",
                cookies={"__Host-superapp_session": issued.secret},
            ) as client,
            lifespan(app),
        ):
            for path in [
                "auth/session",
                "onboarding",
                "workspace/accounts",
                "workspace/status",
                "workspace/insights",
                "workspace/drafts",
                "workspace/studio/capabilities",
                "workspace/studio/history",
                "workspace/studio/reels",
            ]:
                response = await client.get(f"/api/v1/{path}", headers=headers)
                assert response.status_code == 200, (path, response.text)
                assert response.headers["cache-control"] == "private, no-store"
            caps = (await client.get("/api/v1/workspace/studio/capabilities")).json()
            assert caps["history"] and caps["read_only"]
            assert not any(caps[k] for k in ["generation", "processing", "imports", "notes_write"])
            path = "/api/v1/workspace/studio/history"
            history = (await client.get(path + "?limit=50", headers=headers)).json()
            assert len(history["notes"]) == 50 and history["next_cursor"]
            page = (
                await client.get(path + "?cursor=" + history["next_cursor"], headers=headers)
            ).json()
            assert len(page["notes"]) == 3
            history_b = (
                await client.get(path, headers={"X-Social-Account-Id": str(account_b)})
            ).json()
            assert [n["id"] for n in history_b["notes"]] == [str(note_b)]
            assert (
                await client.get(
                    path + "?cursor=" + history["next_cursor"],
                    headers={"X-Social-Account-Id": str(account_b)},
                )
            ).status_code == 400
            for note, account in [
                (notes[0], account_b),
                (note_b, account_a),
                (foreign_note, account_a),
            ]:
                assert (
                    await client.get(
                        f"/api/v1/workspace/studio/notes/{note}",
                        headers={"X-Social-Account-Id": str(account)},
                    )
                ).status_code == 403
            for _ in range(2):  # reload/poll retains saved revisions
                detail = await client.get(
                    f"/api/v1/workspace/studio/notes/{notes[0]}", headers=headers
                )
                assert [r["version"] for r in detail.json()["revisions"]] == [1, 2]
            for account in (account_a, account_b):
                reels = (
                    await client.get(
                        "/api/v1/workspace/studio/reels",
                        headers={"X-Social-Account-Id": str(account)},
                    )
                ).json()
                assert [r["caption"] for r in reels["items"]] == [str(account)]
                assert Decimal(reels["items"][0]["metrics"]["views"]["value"]) == (
                    100 if account == account_a else 200
                )
            for path in [
                "workspace/status",
                "workspace/insights",
                "workspace/studio/history",
                "workspace/studio/reels",
                "workspace/drafts",
            ]:
                assert (
                    await client.get(
                        "/api/v1/" + path, headers={"X-Social-Account-Id": str(account_foreign)}
                    )
                ).status_code >= 400
            for path in [
                "workspace/studio/notes",
                f"workspace/studio/notes/{notes[0]}/generate",
                "workspace/studio/analyze",
                f"social-accounts/instagram/{account_a}/import",
                "social-connections/instagram/start",
                "auth/pilot/login",
            ]:
                assert (
                    await client.post(
                        "/api/v1/" + path,
                        json={},
                        headers={
                            **headers,
                            "Origin": "https://localhost:18573",
                            "X-CSRF-Token": csrf_token(issued.secret),
                        },
                    )
                ).status_code == 403
            for path in [
                f"workspace/accounts/{account_a}/avatar",
                f"workspace/content/{cover_id}/thumbnail",
            ]:
                image = await client.get("/api/v1/" + path, headers=headers)
                assert image.status_code == 200
                assert image.content == photo
                assert image.headers["cache-control"] == "private, no-store"
                assert image.headers["x-content-type-options"] == "nosniff"
                for method in ("POST", "PUT", "DELETE"):
                    assert (await client.request(method, "/api/v1/" + path)).status_code == 403
            assert (
                await client.get(
                    f"/api/v1/workspace/content/{cover_id}/thumbnail",
                    headers={"X-Social-Account-Id": str(account_b)},
                )
            ).status_code == 404
            for path in [
                f"workspace/accounts/{account_b}/avatar",
                f"workspace/accounts/{account_foreign}/avatar",
                f"workspace/content/{uuid4()}/thumbnail",
            ]:
                assert (await client.get("/api/v1/" + path, headers=headers)).status_code == 404
            # Every private read still uses a session, including account listing.
            private = [
                "workspace/accounts",
                "workspace/status",
                "workspace/insights",
                "workspace/drafts",
                "workspace/studio/capabilities",
                "workspace/studio/history",
                "workspace/studio/reels",
                f"workspace/studio/notes/{notes[0]}",
                f"workspace/accounts/{account_a}/avatar",
                f"workspace/content/{cover_id}/thumbnail",
            ]
            for secret in ["", foreign.secret, expired.secret]:
                client.cookies.set("__Host-superapp_session", secret)
                for path in private:
                    assert (await client.get("/api/v1/" + path, headers=headers)).status_code == 401
            client.cookies.set("__Host-superapp_session", issued.secret)
            # Foreign proof cannot revoke either the owner or the foreign account.
            client.cookies.set("__Host-superapp_session", foreign.secret)
            foreign_headers = {
                "Origin": "https://localhost:18573",
                "X-CSRF-Token": csrf_token(foreign.secret),
            }
            assert (
                await client.post("/api/v1/auth/logout-all", headers=foreign_headers)
            ).status_code == 401
            client.cookies.set("__Host-superapp_session", foreign.secret)
            assert (
                await client.post("/api/v1/auth/logout", headers=foreign_headers)
            ).status_code == 204
            await authenticate(db, foreign)
            client.cookies.set("__Host-superapp_session", issued.secret)
            with pytest.raises(RuntimeError, match="read-only"):
                await dispatcher.dispatch_once()
            launcher.start.assert_not_called()
            with pytest.raises(RuntimeError, match="read-only"):
                await get_temporal_client()
            assert await inventory(db) == before
            with monkeypatch.context() as unavailable:
                unavailable.setenv("APP_REDIS_URL", "redis://127.0.0.1:1/0")
                get_settings.cache_clear()
                assert (await client.get("/api/v1/auth/session")).status_code == 503
            get_settings.cache_clear()
            assert not any("FOR UPDATE" in query.upper() for query in statements)
            async with db.sessions() as session:
                assert await session.scalar(text("SHOW transaction_read_only")) == "on"
            with pytest.raises(DBAPIError):
                async with db.sessions.begin() as session:
                    await session.execute(text("UPDATE studio_notes SET note='forbidden'"))
            # Even a valid synthetic proof cannot write through the function in a
            # normal read transaction, under the actual restricted API credentials.
            with pytest.raises(DBAPIError) as read_error:
                async with revocation_sessions.begin() as session:
                    await session.execute(
                        text("SELECT sb_session_control.revoke(:secret,:csrf,true)"),
                        {"secret": issued.secret, "csrf": csrf_token(issued.secret)},
                    )
            assert getattr(read_error.value.orig, "sqlstate", None) == "25006"
            # Logout is the only intentional dataset write and needs Origin+CSRF.
            assert (await client.post("/api/v1/auth/logout")).status_code == 403
            assert (
                await client.post(
                    "/api/v1/auth/logout",
                    headers={
                        "Origin": "https://localhost:18573",
                        "X-CSRF-Token": csrf_token(issued.secret),
                    },
                )
            ).status_code == 204
            client.cookies.set("__Host-superapp_session", issued.secret)
            assert (await client.get("/api/v1/auth/session")).status_code == 401
            client.cookies.set("__Host-superapp_session", second.secret)
            assert (await client.get("/api/v1/auth/session")).status_code == 200
            assert (
                await client.post(
                    "/api/v1/auth/logout-all",
                    headers={
                        "Origin": "https://localhost:18573",
                        "X-CSRF-Token": csrf_token(second.secret),
                    },
                )
            ).status_code == 204
            client.cookies.set("__Host-superapp_session", second.secret)
            assert (await client.get("/api/v1/auth/session")).status_code == 401
            after = await inventory(db)
            assert [name for name in before if before[name] != after[name]] == ["user_sessions"]
            async with db.sessions() as session:
                stored = await session.get(UserSession, issued.session.id)
                assert stored and stored.revoked_at
                assert len(list(await session.scalars(select(OutboxEvent)))) == 28
    finally:
        app.dependency_overrides.clear()
        session_revocation.set(False)
        get_settings.cache_clear()
        event.remove(db.engine.sync_engine, "begin", begin_transaction)
        await uninstall(db, revocation_engine, reader, revoker)
