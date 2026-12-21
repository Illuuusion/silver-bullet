"""Real session/CSRF/SQL tests, only against explicitly selected disposable PostgreSQL."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.content.models import ContentItem
from app.creator_studio.contracts import StudioConflict, StudioUnavailable
from app.creators.models import Creator
from app.identity.models import UserSession
from app.identity.security import csrf_token
from app.infrastructure.database import get_session
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.infrastructure.persistence.studio_models import StudioJob, StudioNote
from app.infrastructure.persistence.trend_library import SavedTrend, TrendLibrary
from app.main import app
from app.social.models import SocialAccount
from app.trends.library import SaveTrend
from test_identity_integration import authenticate, signup
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_trend_library import INVALID_URLS, VALID_URLS

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_library_security_crud_and_generation(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    owner_session = await signup(db)
    owner = await authenticate(db, owner_session)
    other_session = await signup(db, "other-library@example.com")
    other = await authenticate(db, other_session)
    account, foreign_account = uuid4(), uuid4()
    async with db.sessions.begin() as session:
        for key, creator in ((account, owner.creator.id), (foreign_account, other.creator.id)):
            session.add(
                SocialAccount(
                    id=key,
                    creator_id=creator,
                    platform="instagram",
                    external_account_id=str(key),
                    raw_payload={},
                    fetched_at=datetime.now(UTC),
                )
            )
    monkeypatch.setenv("APP_WEB_ORIGIN", "https://localhost")
    monkeypatch.setenv("APP_CREATOR_STUDIO_ENABLED", "true")
    monkeypatch.setenv("APP_CREATOR_STUDIO_OWNER_ID", str(owner_session.session.user_id))
    monkeypatch.setenv("APP_LLM_PROVIDER", "disabled")
    get_settings.cache_clear()
    monkeypatch.setattr("app.api.routes.trends.TrendLibrary", lambda: TrendLibrary(db.sessions))
    monkeypatch.setattr(
        "app.api.routes.creator_studio.CreatorStudio", lambda: CreatorStudio(db.sessions)
    )

    async def session_dependency() -> AsyncGenerator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    app.dependency_overrides[get_session] = session_dependency
    path = "/api/v1/workspace/trends/library"
    headers = {"Origin": "https://localhost", "X-CSRF-Token": csrf_token(owner_session.secret)}
    body = {
        "url": "https://www.instagram.com/reels/DffDw5-xDjO/",
        "category": "study",
        "topic": "Synthetic exams / Учёба",
        "description": "My own description",
        "technique": "Contrast",
        "hashtags": ["#study"],
    }
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://localhost"
        ) as client:
            assert (await client.get(path)).status_code == 401
            assert (
                await client.post(
                    path, json=body, headers={**headers, "Authorization": "Bearer synthetic"}
                )
            ).status_code == 401
            client.cookies.set("__Host-superapp_session", owner_session.secret)
            for bad_headers in (
                {},
                {**headers, "Origin": "https://evil.invalid"},
                {**headers, "X-CSRF-Token": "0" * 64},
            ):
                assert (await client.post(path, json=body, headers=bad_headers)).status_code == 403
            for url in INVALID_URLS:
                if not url.endswith("\n"):
                    assert (
                        await client.post(path, json={**body, "url": url}, headers=headers)
                    ).status_code == 422
            for extra in (
                {"creator_id": str(other.creator.id)},
                {"platform": "youtube"},
                {"transcript": "must not accept"},
                {"thumbnail": "https://localhost"},
            ):
                assert (
                    await client.post(path, json={**body, **extra}, headers=headers)
                ).status_code == 422
            assert (
                await client.post(path, content='{"url":"one","url":"two"}', headers=headers)
            ).status_code == 400
            assert (
                await client.post(path, content="x" * 32769, headers=headers)
            ).status_code == 413
            created = await client.post(path, json=body, headers=headers)
            assert created.status_code == 201, created.text
            row = created.json()
            item = row["id"]
            assert row["original_url"] == body["url"] and "?" not in row["canonical_url"]
            assert row["platform"] == "instagram" and row["version"] == 1
            assert row["canonical_url"] == "https://www.instagram.com/reel/DffDw5-xDjO/"
            assert row["created_at"] == row["updated_at"] or row["created_at"] <= row["updated_at"]
            assert (await client.post(path, json=body, headers=headers)).status_code == 409
            # Copied /reels/ and canonical /reel/ identify the same Workspace bookmark.
            assert (
                await client.post(
                    path, json={**body, "url": row["canonical_url"]}, headers=headers
                )
            ).status_code == 409
            second = await client.post(
                path,
                json={**body, "url": VALID_URLS[2][0], "category": "humor", "topic": "Second"},
                headers=headers,
            )
            assert second.status_code == 201
            listing = await client.get(path)
            assert listing.headers["cache-control"] == "private, no-store"
            assert (
                listing.json()["total"] == 2 and listing.json()["items"][0]["platform"] == "tiktok"
            )
            for params in (
                {"search": "CONTRAST"},
                {"search": "УЧЁБА"},
                {"search": "учёба"},
                {"search": "study"},
                {"category": "study"},
                {"platform": "instagram"},
            ):
                found = (await client.get(path, params=params)).json()
                assert found["total"] >= 1
            assert (await client.get(path, params={"search": "%"})).json()["total"] == 0
            assert (
                await client.get(path, params={"order": "oldest", "limit": 1, "offset": 1})
            ).json()["items"][0]["platform"] == "tiktok"
            for params in ({"platform": "youtube"}, {"offset": -1}, {"limit": 1000}):
                assert (await client.get(path, params=params)).status_code == 422
            edited = {
                key: row[key]
                for key in ("category", "topic", "hashtags", "description", "technique", "version")
            }
            edited["description"] = "Updated original description"
            # Every mutation is protected directly on FastAPI, independent of the Next.js proxy.
            for suffix, payload in (
                ("save", edited),
                ("delete", {}),
                ("ideas", {"language": "ru", "version": 1}),
            ):
                assert (
                    await client.post(f"{path}/{item}/{suffix}", json=payload)
                ).status_code == 403
            changed = await client.post(f"{path}/{item}/save", json=edited, headers=headers)
            assert changed.status_code == 200 and changed.json()["version"] == 2
            assert (
                await client.post(f"{path}/{item}/save", json=edited, headers=headers)
            ).status_code == 409
            # An account header cannot change Workspace ownership.
            assert (
                await client.get(path, headers={"X-Social-Account-Id": str(foreign_account)})
            ).json()["total"] == 2
            client.cookies.set("__Host-superapp_session", other_session.secret)
            other_headers = {
                "Origin": "https://localhost",
                "X-CSRF-Token": csrf_token(other_session.secret),
            }
            assert (await client.get(path)).json()["total"] == 0
            for suffix, payload in (
                ("save", {**edited, "version": 2}),
                ("delete", {}),
                ("ideas", {"language": "en", "version": 2}),
            ):
                result = await client.post(
                    f"{path}/{item}/{suffix}",
                    json=payload,
                    headers={**other_headers, "X-Social-Account-Id": str(foreign_account)},
                )
                assert result.status_code == 404
            # The same publication can be privately saved by another Workspace.
            assert (await client.post(path, json=body, headers=other_headers)).status_code == 201
            client.cookies.set("__Host-superapp_session", owner_session.secret)
            for language in ("ru", "en"):
                idea_headers = {**headers, "X-Social-Account-Id": str(account)}
                assert (
                    await client.post(
                        f"{path}/{item}/ideas",
                        json={"language": language, "version": 1},
                        headers=idea_headers,
                    )
                ).status_code == 409
                note = await client.post(
                    f"{path}/{item}/ideas",
                    json={"language": language, "version": 2},
                    headers=idea_headers,
                )
                assert note.status_code == 201, note.text
                payload = note.json()
                assert payload["social_account_id"] == str(account)
                assert all(
                    value in payload["note"]
                    for value in (body["topic"], edited["description"], body["technique"])
                )
                assert not any(
                    value in payload["note"] for value in ("https://", "DffDw5-xDjO", "#study")
                )
            assert (
                await client.post(
                    f"{path}/{item}/ideas",
                    json={"language": "ru", "version": 2},
                    headers={**headers, "X-Social-Account-Id": str(foreign_account)},
                )
            ).status_code == 404
            readonly = get_settings().model_copy(update={"read_only_enabled": True})
            with monkeypatch.context() as guards:
                guards.setattr("app.api.routes.trends.get_settings", lambda: readonly)
                guards.setattr("app.api.routes.creator_studio.get_settings", lambda: readonly)
                assert (await client.get(path)).status_code == 200
                assert (await client.post(path, json=body, headers=headers)).status_code == 403
                for suffix, payload in (
                    ("save", {**edited, "version": 2}),
                    ("delete", {}),
                    ("ideas", {"language": "ru", "version": 2}),
                ):
                    result = await client.post(
                        f"{path}/{item}/{suffix}",
                        json=payload,
                        headers={**headers, "X-Social-Account-Id": str(account)},
                    )
                    assert result.status_code == 403
            assert (await client.post(f"{path}/{item}/delete", headers=headers)).status_code == 204
            assert (
                await client.post(
                    f"{path}/{item}/save", json={**edited, "version": 2}, headers=headers
                )
            ).status_code == 404
            assert (await client.get(path)).json()["total"] == 1
            # Read queries work in an actual read-only SQL transaction, with no row locks.
            async with db.sessions.begin() as session:
                await session.execute(text("SET TRANSACTION READ ONLY"))
                await TrendLibrary(db.sessions).authorize(session, owner, lock=False)
            # The domain storage boundary also rejects an already-authenticated revoked principal.
            async with db.sessions.begin() as session:
                await session.execute(
                    update(UserSession)
                    .where(UserSession.id == owner.principal.session.id)
                    .values(revoked_at=datetime.now(UTC))
                )
            with pytest.raises(StudioUnavailable):
                await TrendLibrary(db.sessions).create(
                    owner,
                    SaveTrend.model_validate(body),
                )
            assert (await client.get(path)).status_code == 401
        async with db.sessions() as session:
            assert await session.scalar(select(func.count()).select_from(StudioNote)) == 2
            for model in (ContentItem, StudioJob):
                assert await session.scalar(select(func.count()).select_from(model)) == 0
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


async def test_migration_reversible_on_disposable_database(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from alembic import command

    db = isolated_migration_db
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0063")
        command.upgrade(alembic_config(), "head")
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(SavedTrend)) == 0


async def test_workspace_without_connection_concurrent_save_and_cascade(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    owner = await authenticate(db, await signup(db))
    library = TrendLibrary(db.sessions)
    command = SaveTrend(url=VALID_URLS[0][0])
    results = await asyncio.gather(
        library.create(owner, command), library.create(owner, command), return_exceptions=True
    )
    assert sum(isinstance(result, dict) for result in results) == 1
    assert sum(isinstance(result, StudioConflict) for result in results) == 1
    assert (await library.listing(owner))["total"] == 1
    async with db.sessions.begin() as session:
        creator = await session.get(Creator, owner.creator.id)
        assert creator is not None
        await session.delete(creator)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(SavedTrend)) == 0
