"""Real invitation/login, races, cooldown and ownership on disposable PostgreSQL."""

import asyncio
from datetime import timedelta
from functools import partial
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text

from app.api import pilot
from app.api.routes.auth_pilot import get_pilot_access
from app.api.routes.workspace import get_drafts, get_workspace
from app.config import get_settings
from app.identity.application import IdentityService
from app.identity.contracts import AuthenticationFailed
from app.identity.security import aware_now, new_secret
from app.infrastructure import pilot_limits
from app.infrastructure.database import get_session
from app.infrastructure.persistence.creator_drafts import CreatorDrafts
from app.infrastructure.persistence.creator_workspace import GetCreatorWorkspace
from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository
from app.infrastructure.persistence.pilot_access import PilotAccess
from app.main import app
from test_decision_outcome_integration import (
    _api_session,  # pyright: ignore[reportPrivateUsage]
)
from test_draft_publication_integration import imported
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_pilot_access import pilot_settings


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_admission_workflow_isolation_and_disable(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    settings = pilot_settings(database_url=db.url)
    access = PilotAccess(db.sessions)
    invitations = [await access.provision(f"tester-{i}") for i in range(2)]
    monkeypatch.setattr(pilot, "get_settings", lambda: settings)
    monkeypatch.setattr(pilot_limits, "SessionLocal", db.sessions)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session] = partial(_api_session, db)
    app.dependency_overrides[get_pilot_access] = lambda: access
    app.dependency_overrides[get_drafts] = lambda: CreatorDrafts(db.sessions)
    app.dependency_overrides[get_workspace] = lambda: GetCreatorWorkspace(
        basic_scope="unused", insights_scope="unused", sessions=db.sessions
    )
    transport = ASGITransport(app=app, client=("127.0.0.1", 1234))
    try:
        async with (
            AsyncClient(transport=transport, base_url=settings.web_origin or "") as a,
            AsyncClient(transport=transport, base_url=settings.web_origin or "") as b,
        ):
            codes: list[str] = []
            owners: list[dict[str, Any]] = []
            drafts: list[dict[str, Any]] = []
            accounts: list[str] = []
            decisions: list[str] = []
            for i, client in enumerate((a, b)):
                client.headers["Origin"] = settings.web_origin or ""
                result = await client.post(
                    "/api/v1/auth/pilot/redeem",
                    json={"handle": f"tester-{i}", "secret": invitations[i]},
                )
                assert result.status_code == 200, result.text
                codes.append(result.json()["login_code"])
                assert codes[-1] != invitations[i]
                cookie = result.headers["set-cookie"].lower()
                assert (
                    "secure" in cookie
                    and "httponly" in cookie
                    and "path=/" in cookie
                    and "domain=" not in cookie
                )
                assert (
                    await client.post(
                        "/api/v1/auth/pilot/redeem",
                        json={"handle": f"tester-{i}", "secret": invitations[i]},
                    )
                ).status_code == 401
                principal = (await client.get("/api/v1/auth/session")).json()
                owners.append(principal)
                client.headers["X-CSRF-Token"] = principal["csrf_token"]
                status = (await client.get("/api/v1/workspace/status")).json()
                assert status["results"]["decision_available"]
                account = status["connection"]["social_account_id"]
                decision = status["results"]["decision"]["decision_id"]
                accounts.append(account)
                decisions.append(decision)
                client.headers["X-Social-Account-Id"] = account
                used = await client.post(f"/api/v1/workspace/decisions/{decision}/use")
                assert used.status_code == 200, used.text
                drafts.append(used.json())
                duplicate = await client.post(f"/api/v1/workspace/decisions/{decision}/use")
                assert duplicate.json()["id"] == used.json()["id"]
                fields = {
                    name: drafts[i][name]
                    for name in (
                        "version",
                        "concept",
                        "objective",
                        "hook",
                        "intended_content_format",
                    )
                }
                fields["concept"] = f"Private synthetic draft {i}"
                path = f"/api/v1/workspace/drafts/{drafts[i]['id']}/save"
                assert (
                    await client.post(path, json=fields, headers={"X-CSRF-Token": "0" * 64})
                ).status_code == 403
                assert (await client.post(path, json=fields)).status_code == 200
                assert (await client.post(path, json=fields)).status_code == 409
                assert (await client.get(path.removesuffix("/save"))).json()["concept"] == fields[
                    "concept"
                ]
            assert owners[0]["user_id"] != owners[1]["user_id"]
            assert (
                await a.post(f"/api/v1/workspace/decisions/{decisions[1]}/use")
            ).status_code == 404
            assert (
                await a.get(
                    f"/api/v1/workspace/drafts/{drafts[0]['id']}",
                    headers={"X-Social-Account-Id": accounts[1]},
                )
            ).status_code == 404
            assert (await a.get(f"/api/v1/creators/{owners[1]['creator_id']}")).status_code == 404
            foreign = f"/api/v1/workspace/drafts/{drafts[1]['id']}"
            assert (await a.get(foreign)).status_code == 404
            assert (
                await a.post(
                    foreign + "/save",
                    json={
                        "version": 1,
                        "concept": "foreign",
                        "objective": "inform",
                        "hook": "synthetic",
                        "intended_content_format": "short_video",
                    },
                )
            ).status_code == 404
            await imported(db, UUID(accounts[1]), timedelta(hours=1))
            reference = (
                await b.get(f"/api/v1/workspace/drafts/{drafts[1]['id']}/references")
            ).json()[0]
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
            assert (await a.get(f"/api/v1/workspace/drafts/{drafts[0]['id']}")).json()[
                "version"
            ] == 2
            for path in (
                "/api/v1/auth/dev-login",
                "/api/v1/decisions/current",
                "/api/v1/auth/instagram/availability",
                "/docs",
                "/openapi.json",
            ):
                assert (await a.get(path)).status_code == 404
            old = a.cookies.get("__Host-superapp_session")
            assert (await a.post("/api/v1/auth/logout")).status_code == 204
            assert (await a.get("/api/v1/auth/session")).status_code == 401
            assert (
                await a.post(
                    "/api/v1/auth/pilot/login", json={"handle": "tester-0", "secret": codes[0]}
                )
            ).status_code == 200
            async with db.sessions() as session:
                service = IdentityService(SqlAlchemyIdentityRepository(session))
                with pytest.raises(AuthenticationFailed):
                    await service.authenticate_session(old or "")
            await access.revoke("tester-0", disable=True)
            assert (await a.get("/api/v1/auth/session")).status_code == 401
            assert (
                await a.post(
                    "/api/v1/auth/pilot/login", json={"handle": "tester-0", "secret": codes[0]}
                )
            ).status_code == 401
            assert (await b.get("/api/v1/auth/session")).status_code == 200
    finally:
        app.dependency_overrides.clear()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_redeem_expiry_revocation_and_session_races(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    access = PilotAccess(db.sessions)
    invite = await access.provision("racing")
    results = await asyncio.gather(
        *(access.authenticate("racing", invite, redeem=True) for _ in range(4)),
        return_exceptions=True,
    )
    successes = [r for r in results if not isinstance(r, BaseException)]
    assert len(successes) == 1
    assert sum(isinstance(r, AuthenticationFailed) for r in results) == 3
    first, code = successes[0]
    assert code
    sessions = await asyncio.gather(
        *(access.authenticate("racing", code, redeem=False) for _ in range(4))
    )
    async with db.sessions() as session:
        live = await session.scalar(
            text("SELECT count(*) FROM user_sessions WHERE revoked_at IS NULL")
        )
        assert live == 1
        service = IdentityService(SqlAlchemyIdentityRepository(session))
        with pytest.raises(AuthenticationFailed):
            await service.authenticate_session(first.secret)
        live_session_id = await session.scalar(
            text("SELECT id FROM user_sessions WHERE revoked_at IS NULL")
        )
        live_secret = next(
            issued.secret for issued, _ in sessions if issued.session.id == live_session_id
        )
        assert await service.authenticate_session(live_secret)
        with pytest.raises(AuthenticationFailed):
            await service.authenticate_session(live_secret, aware_now() + timedelta(days=8))
    expired = await access.provision("expired")
    async with db.sessions.begin() as session:
        await session.execute(
            text("UPDATE pilot_access SET expires_at=:now WHERE handle='expired'"),
            {"now": aware_now() - timedelta(seconds=1)},
        )
    with pytest.raises(AuthenticationFailed):
        await access.authenticate("expired", expired, redeem=True)
    revoked = await access.provision("revoked")
    await access.revoke("revoked")
    with pytest.raises(AuthenticationFailed):
        await access.authenticate("revoked", revoked, redeem=True)
    await access.revoke("racing")
    with pytest.raises(AuthenticationFailed):
        await access.authenticate("racing", code, redeem=False)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_counters_concurrency_cooldown_and_bounded_storage(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    limiter = pilot_limits.PilotLimits("x" * 43, db.sessions)
    results = await asyncio.gather(*(limiter.allow("auth", "synthetic", 5, 60) for _ in range(12)))
    assert sum(results) == 5
    async with db.sessions() as session:
        row = (await session.execute(text("SELECT * FROM pilot_rate_buckets"))).mappings().one()
        assert row["count"] == 6
        assert "synthetic" not in row["key"]
    monkeypatch.setattr(pilot_limits.time, "time", lambda: 99999999999)
    assert await limiter.allow("auth", "synthetic", 5, 60)
    async with db.sessions() as session:
        assert await session.scalar(text("SELECT count(*) FROM pilot_rate_buckets")) == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_auth_errors_do_not_enumerate_and_network_throttle_persists(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    settings = pilot_settings(database_url=db.url)
    access = PilotAccess(db.sessions)
    await access.provision("known")
    monkeypatch.setattr(pilot, "get_settings", lambda: settings)
    monkeypatch.setattr(pilot_limits, "SessionLocal", db.sessions)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_pilot_access] = lambda: access
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, client=("127.0.0.1", 1)),
            base_url=settings.web_origin or "",
            headers={"Origin": settings.web_origin or ""},
        ) as client:
            path = "/api/v1/auth/pilot/login"
            responses: list[Response] = []
            for i in range(11):
                responses.append(
                    await client.post(path, json={"handle": f"unknown-{i}", "secret": new_secret()})
                )
            known = await client.post(path, json={"handle": "known", "secret": new_secret()})
            assert {response.status_code for response in responses} == {401}
            assert all(response.content == known.content for response in responses)
            assert known.status_code == 401
            for _ in range(18):
                assert (
                    await client.post(path, json={"handle": "known", "secret": new_secret()})
                ).status_code == 401
            blocked = await client.post(path, json={"handle": "unknown", "secret": new_secret()})
            assert blocked.status_code == 429
            assert blocked.headers["retry-after"] == "600"
            # A fresh limiter/service instance cannot evade a persisted network window.
            assert not await pilot_limits.PilotLimits("s" * 43, db.sessions).allow(
                "auth-network", "loopback-proxy", 30, 600
            )
            async with db.sessions() as session:
                assert await session.scalar(text("SELECT count(*) FROM pilot_rate_buckets")) == 5
    finally:
        app.dependency_overrides.clear()
