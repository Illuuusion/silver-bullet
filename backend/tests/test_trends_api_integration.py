"""Real owner/session/CSRF/account boundaries in a disposable PostgreSQL database."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.trends import get_discovery
from app.config import get_settings
from app.content.models import ContentItem
from app.identity.security import csrf_token
from app.infrastructure.database import get_session
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.infrastructure.persistence.studio_models import ReelProfileRow, StudioJob, StudioNote
from app.infrastructure.persistence.trends import SqlTrendStore
from app.infrastructure.synthetic_trends import SyntheticTrendProvider
from app.infrastructure.youtube_trends import YouTubeTrendProvider
from app.main import app
from app.social.models import SocialAccount
from app.trends.service import TrendDiscoveryService
from test_identity_integration import authenticate, signup
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from youtube_fixtures import transport

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("youtube", [False, True])
async def test_save_is_owner_scoped_and_does_not_queue_generation(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch, youtube: bool
) -> None:
    db = isolated_migration_db
    issued = await signup(db)
    principal = await authenticate(db, issued)
    outsider = await authenticate(db, await signup(db, "outsider@example.com"))
    account, foreign = uuid4(), uuid4()
    async with db.sessions.begin() as session:
        for key, creator in ((account, principal.creator.id), (foreign, outsider.creator.id)):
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
    monkeypatch.setenv("APP_CREATOR_STUDIO_ENABLED", "true")
    monkeypatch.setenv("APP_LLM_PROVIDER", "disabled")
    monkeypatch.setenv("APP_CREATOR_STUDIO_OWNER_ID", str(issued.session.user_id))
    monkeypatch.setenv("APP_WEB_ORIGIN", "https://localhost")
    get_settings.cache_clear()

    async def session_dependency() -> AsyncGenerator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    app.dependency_overrides[get_session] = session_dependency
    if youtube:
        yt = YouTubeTrendProvider(
            SqlTrendStore(db.sessions), synthetic=True, transport=transport(datetime.now(UTC), [])
        )
        await yt.collect(datetime.now(UTC), profiles=(0,))
        discovery = TrendDiscoveryService(yt)
    else:
        discovery = TrendDiscoveryService(SyntheticTrendProvider())
    app.dependency_overrides[get_discovery] = lambda: discovery
    monkeypatch.setattr(
        "app.api.routes.creator_studio.CreatorStudio", lambda: CreatorStudio(db.sessions)
    )
    headers = {
        "Origin": "https://localhost",
        "X-CSRF-Token": csrf_token(issued.secret),
        "X-Social-Account-Id": str(account),
    }
    path = "/api/v1/workspace/trends"
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://localhost"
        ) as client:
            assert (await client.get(path)).status_code == 401
            client.cookies.set("__Host-superapp_session", issued.secret)
            feed = await client.get(
                path,
                params={"category": "study", "days": "7", "youtube_consent": str(youtube).lower()},
            )
            assert feed.status_code == 200 and feed.json()["items"]
            assert feed.headers["cache-control"] == "private, no-store"
            body = {
                "item_id": feed.json()["items"][0]["id"],
                "language": "ru",
                "youtube_consent": youtube,
            }
            assert (await client.post(path + "/ideas", json=body)).status_code == 403
            assert (
                await client.post(
                    path + "/ideas",
                    json=body,
                    headers={**headers, "Origin": "https://else.invalid"},
                )
            ).status_code == 403
            assert (
                await client.post(
                    path + "/ideas",
                    json=body,
                    headers={**headers, "X-Social-Account-Id": str(foreign)},
                )
            ).status_code == 404
            saved = await client.post(path + "/ideas", json=body, headers=headers)
            assert saved.status_code == 201
            note = saved.json()
            assert note["social_account_id"] == str(account)
            assert "Тема:" in note["note"] and "http" not in note["note"]
            detail = await client.get(
                f"/api/v1/workspace/studio/notes/{note['id']}", headers=headers
            )
            assert detail.status_code == 200 and not detail.json()["revisions"]
            assert (
                await client.get(
                    f"/api/v1/workspace/studio/notes/{note['id']}",
                    headers={"X-Social-Account-Id": str(foreign)},
                )
            ).status_code == 404
            assert (
                await client.post(
                    path + "/ideas", json={**body, "item_id": "missing"}, headers=headers
                )
            ).status_code == 404
            monkeypatch.setenv("APP_CREATOR_STUDIO_ENABLED", "false")
            get_settings.cache_clear()
            assert (await client.post(path + "/ideas", json=body, headers=headers)).status_code in (
                403,
                404,
            )
        async with db.sessions() as session:
            assert await session.scalar(select(func.count()).select_from(StudioNote)) == 1
            for model in (ContentItem, ReelProfileRow, StudioJob):
                assert await session.scalar(select(func.count()).select_from(model)) == 0
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()
