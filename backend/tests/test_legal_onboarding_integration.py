"""Только новый PostgreSQL cluster на выделенном loopback-порту; без media jobs."""

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic import command
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.email_auth import get_email_auth
from app.api.session_auth import session_cookie_name
from app.config import Settings, get_settings
from app.identity.application import CompleteVerifiedSignup, IdentityService
from app.identity.contracts import AuthenticationFailed
from app.identity.legal import ConsentAction, DocumentReference, LegalAcceptance, LegalUnavailable
from app.identity.models import LoginChallenge, User, UserSession
from app.identity.security import aware_now, csrf_token, new_secret
from app.infrastructure.database import get_session
from app.infrastructure.persistence.identity import (
    SqlAlchemyIdentityRepository,
    SqlAlchemyIdentityUnitOfWork,
)
from app.infrastructure.persistence.legal import (
    LegalDocument,
    LegalEvidence,
    accept,
    authorize_confirmation,
    change_consent,
    has_current_agreement,
)
from app.main import app
from test_email_auth_integration import EMAIL, auth
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest_asyncio.fixture
async def legal_db() -> AsyncIterator[MigrationDatabase]:
    if os.environ.get("RUN_LEGAL_POSTGRES") != "1":
        pytest.skip("opt-in disposable legal PostgreSQL")
    base = make_url(get_settings().database_url)
    assert (base.host, base.port, base.username) == ("127.0.0.1", 58438, "sb_legal")
    name = "legal_test_" + uuid4().hex
    admin = create_engine(
        base.set(drivername="postgresql+psycopg", database="postgres"), isolation_level="AUTOCOMMIT"
    )
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    url = base.set(database=name).render_as_string(hide_password=False)
    engine = create_async_engine(url)
    db = MigrationDatabase(url, async_sessionmaker(engine, expire_on_commit=False), engine)
    try:
        with migration_url(url):
            command.upgrade(alembic_config(), "head")
        yield db
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()
        await engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


async def release(
    db: MigrationDatabase,
    version: str = "synthetic-1",
    kind: str | None = None,
    future: bool = False,
) -> LegalAcceptance:
    refs: dict[str, DocumentReference] = {}
    async with db.sessions.begin() as session:
        for k in [kind] if kind else ["agreement", "privacy"]:
            content = f"Синтетический документ {k} {version}. Не для пользователей."
            row = LegalDocument(
                document_id=f"test-{k}",
                version=version,
                language="ru",
                kind=k,
                title=k,
                content=content,
                sha256=sha256(content.encode()).hexdigest(),
                effective_at=aware_now() + timedelta(days=1 if future else -1),
                status="draft",
            )
            session.add(row)
            await session.flush()
            row.status = "approved"
            await session.flush()
            await session.execute(
                update(LegalDocument)
                .where(
                    LegalDocument.document_id == row.document_id,
                    LegalDocument.status == "active",
                )
                .values(status="retired")
            )
            row.status = "active"
            await session.flush()
            refs[k] = DocumentReference(
                document_id=row.document_id, version=version, language="ru", sha256=row.sha256
            )
    fallback = DocumentReference(document_id="unused", version="1", language="ru", sha256="a" * 64)
    return LegalAcceptance(
        agreement=refs.get("agreement", fallback),
        accepted=True,
        privacy=refs.get("privacy", fallback),
        privacy_acknowledged=True,
    )


def enable(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("APP_LEGAL_ONBOARDING_ENABLED", "true")
    get_settings.cache_clear()
    return Settings(
        legal_onboarding_enabled=True,
        web_origin="https://legal.invalid",
        session_dev_cookie_enabled=True,
    )


async def test_atomic_signup_and_direct_provisioning_guard(
    legal_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = legal_db
    proof = await release(db)
    enable(monkeypatch)
    with pytest.raises(LegalUnavailable):
        await CompleteVerifiedSignup(SqlAlchemyIdentityUnitOfWork(db.sessions)).execute(
            "synthetic@example.invalid", "Test"
        )
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(User)) == 0
    uow = SqlAlchemyIdentityUnitOfWork(db.sessions)
    uow.legal_acceptance = proof
    issued = await CompleteVerifiedSignup(uow).execute("synthetic@example.invalid", "Test")
    async with db.sessions() as session:
        assert await has_current_agreement(session, issued.session.user_id)
        events = (await session.scalars(select(LegalEvidence))).all()
        assert {e.action for e in events} == {"accepted", "acknowledged"}
        assert len(events) == 2 and all(e.version == "synthetic-1" for e in events)
        assert all(e.occurred_at.tzinfo is not None for e in events)


async def test_email_api_cannot_bypass_instagram_only_even_with_valid_proof(
    legal_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = legal_db
    proof = await release(db)
    settings = enable(monkeypatch)
    binding = new_secret()
    # Stage a challenge directly; no mail delivery, OAuth, Redis or provider call.
    async with db.sessions.begin() as session:
        challenge = await IdentityService(
            SqlAlchemyIdentityRepository(session)
        ).create_login_challenge(EMAIL, browser_binding=binding)
    from app.api.email_auth import binding_cookie_name

    async def db_session():
        async with db.sessions() as session:
            yield session

    # Each request gets its own unit of work, as in production.
    app.dependency_overrides[get_email_auth] = lambda: auth(db)
    app.dependency_overrides[get_session] = db_session
    app.dependency_overrides[get_settings] = lambda: settings
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=settings.web_origin or ""
    ) as c:
        c.cookies.set(binding_cookie_name(settings), binding)
        url = "/api/v1/auth/email/complete"
        body = {"token": challenge.secret}
        assert (await c.post(url, json=body)).status_code == 403
        headers = {"Origin": settings.web_origin or ""}
        assert (await c.post(url, json=body, headers=headers)).status_code == 404
        invalid = proof.model_dump()
        invalid["agreement"]["sha256"] = "0" * 64
        assert (
            await c.post(url, json={**body, "legal": invalid}, headers=headers)
        ).status_code == 404
        async with db.sessions() as session:
            assert await session.scalar(select(func.count()).select_from(User)) == 0
            assert await session.scalar(select(LoginChallenge.consumed_at)) is None
        responses = await asyncio.gather(
            *[
                c.post(url, json={**body, "legal": proof.model_dump()}, headers=headers)
                for _ in range(2)
            ]
        )
        assert sorted(r.status_code for r in responses) == [404, 404]
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(User)) == 0
        assert await session.scalar(select(func.count()).select_from(UserSession)) == 0
        assert await session.scalar(select(func.count()).select_from(LegalEvidence)) == 0


async def test_legacy_transition_isolation_csrf_and_immutable_versions(
    legal_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = legal_db
    first = await CompleteVerifiedSignup(SqlAlchemyIdentityUnitOfWork(db.sessions)).execute(
        "legacy@example.invalid", "Legacy"
    )
    other = await CompleteVerifiedSignup(SqlAlchemyIdentityUnitOfWork(db.sessions)).execute(
        "other@example.invalid", "Other"
    )
    proof = await release(db)
    settings = enable(monkeypatch)

    async def db_session():
        async with db.sessions() as session:
            yield session

    app.dependency_overrides[get_session] = db_session
    app.dependency_overrides[get_settings] = lambda: settings
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=settings.web_origin or ""
    ) as c:
        c.cookies.set(session_cookie_name(settings), first.secret)
        assert (await c.get("/api/v1/auth/legal/status")).json() == {
            "required": True,
            "history": [],
        }
        assert (await c.get("/api/v1/onboarding")).status_code == 428
        headers = {"Origin": settings.web_origin or "", "X-CSRF-Token": csrf_token(first.secret)}
        path = "/api/v1/auth/legal/accept"
        assert (
            await c.post(path, json=proof.model_dump(), headers={"Origin": headers["Origin"]})
        ).status_code == 403
        assert (
            await c.post(
                path,
                json={**proof.model_dump(), "user_id": str(other.session.user_id)},
                headers=headers,
            )
        ).status_code == 422
        responses = await asyncio.gather(
            *[c.post(path, json=proof.model_dump(), headers=headers) for _ in range(2)]
        )
        assert all(r.status_code == 204 for r in responses)
        assert len((await c.get("/api/v1/auth/legal/status")).json()["history"]) == 2
        assert (await c.get("/api/v1/onboarding")).status_code == 200
        await release(db, "synthetic-2")
        assert (await c.get("/api/v1/auth/legal/status")).json()["required"] is True
        assert (await c.post(path, json=proof.model_dump(), headers=headers)).status_code == 428
        archive = await c.get("/api/v1/auth/legal/documents/test-agreement/synthetic-1/ru")
        assert archive.json()["sha256"] == proof.agreement.sha256
        c.cookies.set(session_cookie_name(settings), other.secret)
        assert (await c.get("/api/v1/auth/legal/status")).json()["history"] == []
    async with db.sessions.begin() as session:
        with pytest.raises(DBAPIError):
            await session.execute(update(LegalEvidence).values(action="withdrawn"))
    async with db.sessions.begin() as session:
        with pytest.raises(DBAPIError):
            await session.execute(update(LegalDocument).values(content="Changed"))


async def test_future_release_and_draft_cannot_be_accepted(
    legal_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = legal_db
    issued = await CompleteVerifiedSignup(SqlAlchemyIdentityUnitOfWork(db.sessions)).execute(
        "future@example.invalid", "Future"
    )
    proof = await release(db, future=True)
    enable(monkeypatch)
    async with db.sessions.begin() as session:
        with pytest.raises(LegalUnavailable):
            await accept(session, issued.session.user_id, proof, "account_confirmation")
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(LegalEvidence)) == 0


async def test_optional_consent_is_separate_withdrawable_and_idempotent(
    legal_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = legal_db
    issued = await CompleteVerifiedSignup(SqlAlchemyIdentityUnitOfWork(db.sessions)).execute(
        "optional@example.invalid", "Optional"
    )
    proof = await release(db)
    await release(db, kind="consent")
    enable(monkeypatch)
    async with db.sessions.begin() as session:
        await accept(session, issued.session.user_id, proof, "account_confirmation")
        assert await session.scalar(select(func.count()).select_from(LegalEvidence)) == 2
        doc = await session.get(LegalDocument, ("test-consent", "synthetic-1", "ru"))
        assert doc is not None
        ref = DocumentReference(
            document_id=doc.document_id, version=doc.version, language="ru", sha256=doc.sha256
        )
        # Registration works without an optional grant.
        assert await has_current_agreement(session, issued.session.user_id)

    async def grant() -> None:
        async with db.sessions.begin() as session:
            await change_consent(
                session, issued.session.user_id, ConsentAction(document=ref, action="granted")
            )

    await asyncio.gather(grant(), grant())
    async with db.sessions.begin() as session:
        await session.execute(
            update(LegalDocument)
            .where(LegalDocument.document_id == ref.document_id)
            .values(status="retired")
        )
    async with db.sessions.begin() as session:
        for _ in range(2):
            await change_consent(
                session, issued.session.user_id, ConsentAction(document=ref, action="withdrawn")
            )
    async with db.sessions() as session:
        events = (
            await session.scalars(
                select(LegalEvidence)
                .where(LegalEvidence.document_id == ref.document_id)
                .order_by(LegalEvidence.occurred_at)
            )
        ).all()
        assert [e.action for e in events] == ["granted", "withdrawn"]
        assert await has_current_agreement(session, issued.session.user_id)


async def test_migration_empty_downgrade_and_draft_hash_guards(
    legal_db: MigrationDatabase,
) -> None:
    db = legal_db
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0061")
        command.upgrade(alembic_config(), "0062")
    async with db.sessions.begin() as session:
        with pytest.raises(DBAPIError):
            session.add(
                LegalDocument(
                    document_id="test",
                    version="1",
                    language="ru",
                    kind="agreement",
                    title="Test",
                    content="Синтетика",
                    sha256="0" * 64,
                    status="draft",
                )
            )
            await session.flush()
    async with db.sessions.begin() as session:
        content = "TODO: Неутверждённый документ"
        session.add(
            LegalDocument(
                document_id="test",
                version="1",
                language="ru",
                kind="agreement",
                title="Test",
                content=content,
                sha256=sha256(content.encode()).hexdigest(),
                effective_at=aware_now(),
                status="draft",
            )
        )
    async with db.sessions.begin() as session:
        with pytest.raises(DBAPIError):
            await session.execute(update(LegalDocument).values(status="approved"))
    with migration_url(db.url), pytest.raises(DBAPIError, match="Cannot downgrade"):
        command.downgrade(alembic_config(), "0061")


async def test_unprepared_entrypoints_are_closed_before_any_provider_call(
    legal_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = enable(monkeypatch)
    app.dependency_overrides[get_settings] = lambda: settings
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://legal.invalid") as c:
        headers = {"Origin": "https://legal.invalid"}
        assert (await c.post("/api/v1/auth/dev-login", headers=headers)).status_code == 404
        assert (await c.post("/api/v1/auth/instagram/start", headers=headers)).status_code == 503
        assert (
            await c.post(
                "/api/v1/auth/pilot/login",
                headers=headers,
                json={"handle": "synthetic", "secret": "a" * 43},
            )
        ).status_code == 404


async def test_revoked_actor_cannot_confirm_after_authentication(
    legal_db: MigrationDatabase,
) -> None:
    db = legal_db
    issued = await CompleteVerifiedSignup(SqlAlchemyIdentityUnitOfWork(db.sessions)).execute(
        "revoked@example.invalid", "Revoked"
    )
    async with db.sessions.begin() as session:
        await session.execute(update(UserSession).values(revoked_at=aware_now()))
    async with db.sessions.begin() as session:
        with pytest.raises(AuthenticationFailed):
            await authorize_confirmation(session, issued.session.user_id, issued.session.id)
