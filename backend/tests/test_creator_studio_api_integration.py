"""Real session/Origin/CSRF boundary, without dispatching any model call."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.identity.security import csrf_token
from app.infrastructure.database import get_session
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.main import app
from app.social.models import SocialAccount
from test_identity_integration import authenticate, signup
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_browser_commands_require_owned_session_origin_and_csrf(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    issued = await signup(db)
    principal = await authenticate(db, issued)
    async with db.sessions.begin() as db_session:
        db_session.add(
            SocialAccount(
                creator_id=principal.creator.id,
                platform="instagram",
                external_account_id="synthetic-studio-account",
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
        )
    monkeypatch.setenv("APP_CREATOR_STUDIO_ENABLED", "true")
    monkeypatch.setenv("APP_LLM_PROVIDER", "disabled")
    monkeypatch.setenv("APP_CREATOR_STUDIO_OWNER_ID", str(issued.session.user_id))
    monkeypatch.setenv("APP_WEB_ORIGIN", "https://localhost")
    get_settings.cache_clear()

    async def session() -> AsyncGenerator[AsyncSession]:
        async with db.sessions() as value:
            yield value

    app.dependency_overrides[get_session] = session
    monkeypatch.setattr(
        "app.api.routes.creator_studio.CreatorStudio", lambda: CreatorStudio(db.sessions)
    )
    headers = {"Origin": "https://localhost", "X-CSRF-Token": csrf_token(issued.secret)}
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://localhost",
            cookies={"__Host-superapp_session": issued.secret},
        ) as client:
            path = "/api/v1/workspace/studio/notes"
            body = {"note": "A note", "language": "en", "version": 0}
            assert (await client.post(path, json=body)).status_code == 403
            assert (
                await client.post(
                    path, json=body, headers={**headers, "Origin": "https://other.invalid"}
                )
            ).status_code == 403
            saved = await client.post(path, json=body, headers=headers)
            assert saved.status_code == 200
            note_id = saved.json()["id"]
            result = await client.post(
                f"{path}/{note_id}/generate",
                headers=headers,
                json={"command_id": str(uuid4()), "version": 1},
            )
            assert result.status_code == 202
            job_id = result.json()["id"]
            canceled = await client.post(
                f"/api/v1/workspace/studio/jobs/{job_id}/cancel", headers=headers
            )
            assert canceled.status_code == 200 and canceled.json()["state"] == "canceled"
            history = await client.get("/api/v1/workspace/studio/history")
            assert history.json()["notes"][0]["id"] == note_id
            assert history.headers["cache-control"] == "private, no-store"
            assert (await client.post(f"{path}/{note_id}/delete")).status_code == 403
            assert (
                await client.post(
                    f"{path}/{note_id}/delete",
                    headers={**headers, "Origin": "https://other.invalid"},
                )
            ).status_code == 403
            assert (
                await client.post(f"{path}/{note_id}/delete", headers=headers)
            ).status_code == 200
            assert (await client.get(f"{path}/{note_id}")).status_code == 403
            assert not (await client.get("/api/v1/workspace/studio/history")).json()["notes"]
            assert (await client.post(f"{path}/{note_id}/restore")).status_code == 403
            assert (
                await client.post(f"{path}/{note_id}/restore", headers=headers)
            ).status_code == 200
            assert (await client.get(f"{path}/{note_id}")).json()["note"] == "A note"
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()
