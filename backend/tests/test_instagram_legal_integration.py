"""Real disposable PostgreSQL: verified OAuth boundary -> restricted legal -> app."""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.instagram_legal import pending_cookie_name
from app.api.session_auth import session_cookie_name
from app.config import get_settings
from app.identity.application import IdentityService
from app.identity.contracts import AuthenticationFailed
from app.identity.models import User, UserSession
from app.identity.security import aware_now, csrf_token
from app.infrastructure.database import get_session
from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository
from app.infrastructure.persistence.legal import LegalEvidence
from app.main import app
from test_instagram_auth_integration import authorization, persistence
from test_legal_onboarding_integration import enable, release
from test_legal_onboarding_integration import legal_db as legal_db
from test_media_analysis_artifacts_integration import MigrationDatabase

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def client_setup(db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch):
    settings = enable(monkeypatch)

    async def session() -> AsyncIterator[AsyncSession]:
        async with db.sessions() as current:
            yield current

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_settings] = lambda: settings
    return settings


async def test_first_oauth_no_app_cookie_or_api_access_until_exact_confirmation(
    legal_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = legal_db
    proof = await release(db)
    settings = await client_setup(db, monkeypatch)
    issued = await persistence(db).complete(
        *authorization(), signup_enabled=True, previous_session=""
    )
    assert issued.legal_required
    async with db.sessions() as session:
        with pytest.raises(AuthenticationFailed):
            await IdentityService(SqlAlchemyIdentityRepository(session)).authenticate_session(
                issued.secret
            )
        assert await session.scalar(select(func.count()).select_from(LegalEvidence)) == 0
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=settings.web_origin or ""
    ) as c:
        c.cookies.set(pending_cookie_name(settings), issued.secret)
        assert (await c.get("/api/v1/auth/session")).status_code == 401
        # Even stealing the capability into the ordinary cookie cannot grant app authority.
        c.cookies.set(session_cookie_name(settings), issued.secret)
        assert (await c.get("/api/v1/onboarding")).status_code == 401
        status = (await c.get("/api/v1/auth/legal/pending")).json()
        assert status["csrf_token"] == csrf_token(issued.secret)
        url = "/api/v1/auth/legal/pending/accept"
        headers = {"Origin": settings.web_origin or "", "X-CSRF-Token": status["csrf_token"]}
        assert (await c.post(url, json=proof.model_dump())).status_code == 403
        assert (
            await c.post(
                url, json=proof.model_dump(), headers={"Origin": settings.web_origin or ""}
            )
        ).status_code == 403
        for invalid in (
            proof.model_copy(update={"accepted": False}),
            proof.model_copy(update={"privacy_acknowledged": False}),
        ):
            assert (
                await c.post(url, json=invalid.model_dump(), headers=headers)
            ).status_code == 428
        assert (
            await c.post(
                url,
                json={**proof.model_dump(), "user_id": str(issued.session.user_id)},
                headers=headers,
            )
        ).status_code == 422
        result = await c.post(url, json=proof.model_dump(), headers=headers)
        assert result.status_code == 204
        assert (await c.get("/api/v1/onboarding")).status_code == 200
        assert (await c.get("/api/v1/auth/legal/pending")).status_code == 401
        assert (await c.get("/api/v1/auth/legal/status")).json()["required"] is False
        # Replay of captured capability after successful confirmation fails.
        c.cookies.set(pending_cookie_name(settings), issued.secret)
        assert (await c.post(url, json=proof.model_dump(), headers=headers)).status_code == 401
    async with db.sessions() as session:
        events = (await session.scalars(select(LegalEvidence))).all()
        assert len(events) == 2 and all(e.user_id == issued.session.user_id for e in events)
    again = await persistence(db).complete(
        *authorization(), signup_enabled=False, previous_session=""
    )
    assert again.legal_required is False
    async with db.sessions() as session:
        assert (
            await IdentityService(SqlAlchemyIdentityRepository(session)).authenticate_session(
                again.secret
            )
        ).principal.user.id == issued.session.user_id


async def test_oauth_and_confirm_concurrency_new_release_and_other_account(
    legal_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = legal_db
    proof = await release(db)
    settings = await client_setup(db, monkeypatch)
    store = persistence(db)
    issued, other_tab = await asyncio.gather(
        *[
            store.complete(*authorization(), signup_enabled=True, previous_session="")
            for _ in range(2)
        ]
    )
    assert issued.session.user_id == other_tab.session.user_id
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(User)) == 1

    async def confirm(secret: str):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=settings.web_origin or ""
        ) as c:
            c.cookies.set(pending_cookie_name(settings), secret)
            return await c.post(
                "/api/v1/auth/legal/pending/accept",
                json=proof.model_dump(),
                headers={"Origin": settings.web_origin or "", "X-CSRF-Token": csrf_token(secret)},
            )

    results = await asyncio.gather(confirm(issued.secret), confirm(issued.secret))
    assert sorted(r.status_code for r in results) == [204, 401]
    assert (await confirm(other_tab.secret)).status_code == 204
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(LegalEvidence)) == 2
    # A new agreement causes legal gating again; existing evidence remains immutable.
    await release(db, version="synthetic-2", kind="agreement")
    changed = await store.complete(*authorization(), signup_enabled=False, previous_session="")
    assert changed.legal_required
    assert (await confirm(changed.secret)).status_code == 428
    foreign = await store.complete(
        *authorization(subject="foreign", resource="foreign-resource"),
        signup_enabled=True,
        previous_session="",
    )
    assert foreign.legal_required and foreign.session.user_id != issued.session.user_id
    async with db.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(LegalEvidence)
                .where(LegalEvidence.user_id == foreign.session.user_id)
            )
            == 0
        )


@pytest.mark.parametrize("mode", ["cancel", "expiry", "revoked", "disabled"])
async def test_pending_refusal_and_expiry_leave_no_evidence(
    legal_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    db = legal_db
    proof = await release(db)
    settings = await client_setup(db, monkeypatch)
    issued = await persistence(db).complete(
        *authorization(), signup_enabled=True, previous_session=""
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=settings.web_origin or ""
    ) as c:
        c.cookies.set(pending_cookie_name(settings), issued.secret)
        headers = {"Origin": settings.web_origin or "", "X-CSRF-Token": csrf_token(issued.secret)}
        if mode == "cancel":
            assert (
                await c.post("/api/v1/auth/legal/pending/cancel", headers=headers)
            ).status_code == 204
            c.cookies.set(pending_cookie_name(settings), issued.secret)
        else:
            async with db.sessions.begin() as session:
                if mode == "disabled":
                    await session.execute(update(User).values(status="disabled"))
                elif mode == "revoked":
                    await session.execute(update(UserSession).values(revoked_at=aware_now()))
                else:
                    now = aware_now()
                    await session.execute(
                        update(UserSession).values(
                            authenticated_at=now - timedelta(minutes=20),
                            expires_at=now - timedelta(minutes=1),
                        )
                    )
        assert (
            await c.post(
                "/api/v1/auth/legal/pending/accept", json=proof.model_dump(), headers=headers
            )
        ).status_code == 401
        assert (await c.get("/api/v1/auth/session")).status_code == 401
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(LegalEvidence)) == 0
