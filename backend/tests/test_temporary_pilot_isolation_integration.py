"""Two synthetic browser principals; no invitation issuance or provider calls."""

from datetime import timedelta
from functools import partial
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.routes.workspace import get_drafts
from app.config import Settings, get_settings
from app.creators.models import Creator
from app.decision.decision import DecisionStatus
from app.identity.application import IdentityService
from app.identity.contracts import IssuedSession
from app.identity.models import User
from app.identity.security import csrf_token
from app.infrastructure.database import get_session
from app.infrastructure.persistence.creator_drafts import CreatorDrafts
from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository
from app.main import app
from test_decision_outcome_integration import (
    _api_session,  # pyright: ignore[reportPrivateUsage]
)
from test_decision_outcome_integration import (
    _seed as seed_decision,  # pyright: ignore[reportPrivateUsage]
)
from test_draft_publication_integration import imported
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db


@pytest.mark.integration
@pytest.mark.asyncio
async def test_two_secure_sessions_draft_isolation_and_revocation(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    owners = [await seed_decision(db, DecisionStatus.GENERIC_IDEATION) for _ in range(2)]
    sessions: list[IssuedSession] = []
    async with db.sessions.begin() as transaction:
        for creator, _, _, _ in owners:
            user = User()
            transaction.add(user)
            await transaction.flush()
            model = await transaction.get(Creator, creator)
            assert model
            model.owner_user_id = user.id
            await transaction.flush()
            sessions.append(
                await IdentityService(SqlAlchemyIdentityRepository(transaction)).issue_session(
                    user.id
                )
            )
    # HTTPS cookie policy without starting SES/email dispatch or production workers.
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        environment="test",
        web_origin="https://pilot.example.invalid",
        development_auth_enabled=False,
        mail_adapter="ses",
        email_sender_address="synthetic@example.invalid",
        ses_region="us-east-1",
    )
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session] = partial(_api_session, db)
    app.dependency_overrides[get_drafts] = lambda: CreatorDrafts(db.sessions)
    assert settings.web_origin is not None
    try:
        async with (
            AsyncClient(transport=ASGITransport(app=app), base_url=settings.web_origin) as a,
            AsyncClient(transport=ASGITransport(app=app), base_url=settings.web_origin) as b,
        ):
            clients = [a, b]
            drafts: list[dict[str, Any]] = []
            for client, issued, (_, account, decision, _) in zip(
                clients, sessions, owners, strict=True
            ):
                client.cookies.set("__Host-superapp_session", issued.secret)
                identity = await client.get("/api/v1/auth/session")
                assert identity.status_code == 200
                assert identity.json()["user_id"] == str(issued.session.user_id)
                assert issued.secret not in identity.text
                client.headers.update(
                    {
                        "Origin": settings.web_origin or "",
                        "X-CSRF-Token": csrf_token(issued.secret),
                        "X-Social-Account-Id": str(account),
                    }
                )
                used = await client.post(f"/api/v1/workspace/decisions/{decision}/use")
                assert used.status_code == 200
                drafts.append(used.json())
            assert sessions[0].session.user_id != sessions[1].session.user_id
            assert drafts[0]["id"] != drafts[1]["id"]
            for index, client in enumerate(clients):
                own = drafts[index]
                foreign = drafts[1 - index]
                path = f"/api/v1/workspace/drafts/{foreign['id']}"
                fields = {
                    name: foreign[name]
                    for name in (
                        "version",
                        "concept",
                        "objective",
                        "hook",
                        "intended_content_format",
                    )
                }
                assert (await client.get(path)).status_code == 404
                assert (await client.post(path + "/save", json=fields)).status_code == 404
                assert (await client.delete(path)).status_code == 405
                _, foreign_account, foreign_decision, _ = owners[1 - index]
                assert (
                    await client.post(f"/api/v1/workspace/decisions/{foreign_decision}/use")
                ).status_code == 404
                assert (
                    await client.get(path, headers={"X-Social-Account-Id": str(foreign_account)})
                ).status_code == 404
                own_path = f"/api/v1/workspace/drafts/{own['id']}"
                own_fields = {name: own[name] for name in fields}
                own_fields["concept"] = f"Synthetic private draft {index}"
                for headers in (
                    {"Origin": "https://foreign.example.invalid"},
                    {"X-CSRF-Token": csrf_token(sessions[1 - index].secret)},
                ):
                    assert (
                        await client.post(own_path + "/save", json=own_fields, headers=headers)
                    ).status_code == 403
                assert (await client.post(own_path + "/save", json=own_fields)).status_code == 200
                assert (await client.post(own_path + "/save", json=own_fields)).status_code == 409
                assert (await client.get(own_path)).json()["concept"] == own_fields["concept"]
                own_list = (await client.get("/api/v1/workspace/drafts")).json()
                assert {item["id"] for item in own_list} == {own["id"]}
            # A reference exists only in B's synthetic canonical account.
            await imported(db, owners[1][1], timedelta(hours=1))
            b_path = f"/api/v1/workspace/drafts/{drafts[1]['id']}"
            reference = (await b.get(b_path + "/references")).json()[0]
            forged = {
                **{
                    key: value
                    for key, value in reference.items()
                    if key not in {"permalink", "caption"}
                },
                "topic": "Synthetic foreign subject",
                "topic_confirmed": True,
            }
            assert (
                await a.post(
                    f"/api/v1/workspace/drafts/{drafts[0]['id']}/prepare",
                    json={
                        "version": 2,
                        "language": "en",
                        "creator_context": {"reel_reference": forged},
                    },
                )
            ).status_code == 409
            rejected = (await a.get(f"/api/v1/workspace/drafts/{drafts[0]['id']}")).json()
            assert rejected["version"] == 2
            assert rejected["creator_context"] == drafts[0]["creator_context"]
            old_cookie = sessions[0].secret
            logout = await a.post("/api/v1/auth/logout-all")
            assert logout.status_code == 204
            cookie = logout.headers["set-cookie"].lower()
            assert "secure" in cookie and "httponly" in cookie and "samesite=lax" in cookie
            assert "path=/" in cookie and "domain=" not in cookie
            a.cookies.clear()
            a.cookies.set("__Host-superapp_session", old_cookie)
            assert (await a.get("/api/v1/auth/session")).status_code == 401
            assert (await a.get("/api/v1/workspace/drafts")).status_code == 401
            assert (await b.get("/api/v1/auth/session")).status_code == 200
    finally:
        app.dependency_overrides.clear()
