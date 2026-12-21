"""Real PostgreSQL identity transactions, races, browser boundary and isolation."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from alembic import command
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.creator_auth import issue_creator_token
from app.config import Settings, get_settings
from app.creators.models import Creator
from app.identity import models as m
from app.identity.application import CompleteLoginChallenge, CompleteVerifiedSignup, IdentityService
from app.identity.contracts import AuthenticationFailed, IdentityConflict, IssuedSession
from app.identity.security import csrf_token, digest, new_secret
from app.infrastructure.database import get_session
from app.infrastructure.persistence.identity import (
    SqlAlchemyIdentityRepository,
    SqlAlchemyIdentityUnitOfWork,
)
from app.main import app
from app.social.models import SocialAccount, SocialPlatform
from test_creator_auth import production_settings
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def uow(db: MigrationDatabase) -> SqlAlchemyIdentityUnitOfWork:
    return SqlAlchemyIdentityUnitOfWork(db.sessions)


async def signup(db: MigrationDatabase, email: str = "a@example.com") -> IssuedSession:
    return await CompleteVerifiedSignup(uow(db)).execute(email, "Creator")


async def authenticate(db: MigrationDatabase, issued: IssuedSession):
    async with db.sessions() as session:
        return await IdentityService(SqlAlchemyIdentityRepository(session)).authenticate_session(
            issued.secret
        )


async def test_concurrent_duplicate_signup_is_one_atomic_owner(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    results = await asyncio.gather(*(signup(db) for _ in range(4)), return_exceptions=True)
    assert sum(isinstance(result, IssuedSession) for result in results) == 1
    assert sum(isinstance(result, IdentityConflict) for result in results) == 3
    async with db.sessions() as session:
        for model in (m.User, m.AuthIdentity, Creator, m.UserSession):
            assert await session.scalar(select(func.count()).select_from(model)) == 1
        owner = await session.scalar(select(Creator.owner_user_id))
        identity_user = await session.scalar(select(m.AuthIdentity.user_id))
        assert owner is not None and owner == identity_user
    # A later duplicate also fails deterministically and does not mint a session.
    with pytest.raises(IdentityConflict):
        await signup(db)


async def test_signup_failure_rolls_back_all_rows(isolated_migration_db: MigrationDatabase) -> None:
    db = isolated_migration_db
    with pytest.raises(ValueError):
        await CompleteVerifiedSignup(uow(db)).execute("failed@example.com", "")
    async with db.sessions() as session:
        for model in (m.User, Creator, m.AuthIdentity, m.UserSession):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_challenge_concurrent_single_use_and_no_raw_secrets(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    async with uow(db) as transaction:
        challenge = await IdentityService(transaction.identities).create_login_challenge(
            "first@example.com"
        )
        await transaction.commit()
    results = await asyncio.gather(
        *(
            CompleteLoginChallenge(uow(db)).execute(
                challenge.secret, challenge.browser_binding, "First"
            )
            for _ in range(3)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(result, IssuedSession) for result in results) == 1
    assert sum(isinstance(result, AuthenticationFailed) for result in results) == 2
    async with db.sessions() as session:
        row = await session.get(m.LoginChallenge, challenge.challenge.id)
        assert row is not None and row.consumed_at is not None
        assert row.secret_digest == digest("challenge", challenge.secret)
        assert row.browser_binding_digest == digest("binding", challenge.browser_binding)
        for model in (m.User, m.AuthIdentity, Creator, m.UserSession):
            assert await session.scalar(select(func.count()).select_from(model)) == 1
        persisted = (
            await session.execute(text("SELECT row_to_json(s)::text FROM user_sessions s"))
        ).scalar_one()
        winner = next(result for result in results if isinstance(result, IssuedSession))
        assert winner.secret not in persisted and challenge.secret not in persisted
        assert challenge.secret not in repr(challenge) and challenge.browser_binding not in repr(
            challenge
        )


async def test_challenge_binding_expiry_and_failed_completion_rollback(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    now = datetime.now(UTC)
    async with uow(db) as transaction:
        service = IdentityService(transaction.identities)
        challenge = await service.create_login_challenge("first@example.com", now=now)
        await transaction.commit()
    for secret, binding, moment in (
        (challenge.secret, new_secret(), now),
        (new_secret(), challenge.browser_binding, now),
        (challenge.secret, challenge.browser_binding, now + timedelta(minutes=10)),
    ):
        async with uow(db) as transaction:
            with pytest.raises(AuthenticationFailed):
                await IdentityService(transaction.identities).consume_login_challenge(
                    secret, binding, moment
                )
    with pytest.raises(ValueError):
        await CompleteLoginChallenge(uow(db)).execute(
            challenge.secret, challenge.browser_binding, ""
        )
    issued = await CompleteLoginChallenge(uow(db)).execute(
        challenge.secret, challenge.browser_binding, "First"
    )
    assert (await authenticate(db, issued)).creator.display_name == "First"
    # An existing mailbox signs in to the same User, never a second Creator.
    async with uow(db) as transaction:
        challenge = await IdentityService(transaction.identities).create_login_challenge(
            "first@example.com", issued.session.user_id
        )
        await transaction.commit()
    again = await CompleteLoginChallenge(uow(db)).execute(
        challenge.secret, challenge.browser_binding, "Ignored"
    )
    assert again.session.user_id == issued.session.user_id
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Creator)) == 1
        assert await session.scalar(select(func.count()).select_from(m.UserSession)) == 2


async def test_multi_device_logout_and_logout_all_race(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    a = await signup(db)
    async with uow(db) as transaction:
        b = await IdentityService(transaction.identities).issue_session(a.session.user_id)
        await transaction.commit()
    owner = await authenticate(db, a)
    assert (await authenticate(db, b)).creator.id == owner.creator.id
    # A reader may authenticate before commit; its next query must see revocation.
    async with db.sessions() as reader:
        service = IdentityService(SqlAlchemyIdentityRepository(reader))
        await service.authenticate_session(a.secret)
        async with uow(db) as transaction:
            await IdentityService(transaction.identities).revoke_current_session(owner)
            await service.authenticate_session(a.secret)
            await transaction.commit()
        with pytest.raises(AuthenticationFailed):
            await service.authenticate_session(a.secret)
    await authenticate(db, b)
    async with uow(db) as transaction:
        c = await IdentityService(transaction.identities).issue_session(a.session.user_id)
        await transaction.commit()
    async with uow(db) as transaction:
        await IdentityService(transaction.identities).revoke_all_sessions(a.session.user_id)
        await transaction.commit()
    for issued in (a, b, c):
        with pytest.raises(AuthenticationFailed):
            await authenticate(db, issued)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Creator)) == 1


async def test_disabled_user_ownerless_and_unique_owner(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    issued = await signup(db)
    async with uow(db) as transaction:
        with pytest.raises(IdentityConflict):
            await IdentityService(transaction.identities).create_owned_creator(
                issued.session.user_id, "Second"
            )
    async with db.sessions.begin() as session:
        legacy = Creator(display_name="Legacy")
        session.add(legacy)
        await session.execute(
            update(m.User).where(m.User.id == issued.session.user_id).values(status="disabled")
        )
    with pytest.raises(AuthenticationFailed):
        await authenticate(db, issued)
    async with uow(db) as transaction:
        with pytest.raises(AuthenticationFailed):
            await IdentityService(transaction.identities).issue_session(issued.session.user_id)
    async with db.sessions() as session:
        assert (await session.get(Creator, legacy.id)).owner_user_id is None  # pyright: ignore[reportOptionalMemberAccess]
        assert (
            await session.scalar(select(Creator.owner_user_id).where(Creator.id != legacy.id))
            == issued.session.user_id
        )
    with pytest.raises(IntegrityError):
        async with db.sessions.begin() as session:
            await session.execute(delete(m.User).where(m.User.id == issued.session.user_id))
    # A User without Creator fails closed even with an otherwise live imported session.
    async with uow(db) as transaction:
        service = IdentityService(transaction.identities)
        orphan = await service.create_user()
        with pytest.raises(AuthenticationFailed):
            await service.issue_session(orphan.id)
        await transaction.commit()
    async with db.sessions.begin() as session:
        await session.execute(
            update(m.UserSession)
            .where(m.UserSession.id == issued.session.id)
            .values(user_id=orphan.id)
        )
    with pytest.raises(AuthenticationFailed):
        await authenticate(db, issued)


async def test_fixed_expiry_timezone_and_no_revival(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    now = datetime(2026, 9, 1, tzinfo=UTC)
    async with uow(db) as transaction:
        issued = await IdentityService(transaction.identities).signup_verified_email(
            "time@example.com", "Time", now
        )
        await transaction.commit()
    async with db.sessions() as session:
        service = IdentityService(SqlAlchemyIdentityRepository(session))
        for _ in range(2):
            principal = await service.authenticate_session(issued.secret, now + timedelta(days=6))
            assert principal.principal.session.expires_at == now + timedelta(days=7)
        await service.authenticate_session(
            issued.secret, (now + timedelta(days=6)).astimezone(timezone(timedelta(hours=3)))
        )
        for moment in (now + timedelta(days=7), now + timedelta(days=8)):
            with pytest.raises(AuthenticationFailed):
                await service.authenticate_session(issued.secret, moment)
        with pytest.raises(ValueError):
            await service.authenticate_session(issued.secret, datetime(2026, 9, 2))
        row = await session.get(m.UserSession, issued.session.id)
        assert row is not None and row.expires_at == issued.session.expires_at


async def test_session_api_csrf_isolation_and_operator_coexistence(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    a, b = await signup(db), await signup(db, "b@example.com")
    pa, pb = await authenticate(db, a), await authenticate(db, b)
    async with db.sessions.begin() as session:
        accounts: list[SocialAccount] = []
        for creator in (pa.creator.id, pb.creator.id):
            account = SocialAccount(
                creator_id=creator,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(uuid4()),
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
            session.add(account)
            accounts.append(account)
        legacy = Creator(display_name="Legacy")
        session.add(legacy)
    async with db.sessions() as session:
        service = IdentityService(SqlAlchemyIdentityRepository(session))
        await service.assert_account_owned_by_creator(pa.creator.id, accounts[0].id)
        with pytest.raises(AuthenticationFailed):
            await service.assert_account_owned_by_creator(pa.creator.id, accounts[1].id)
        assert (await service.resolve_owned_creator(a.session.user_id)).id == pa.creator.id
    config = production_settings()
    config = Settings(_env_file=None, **(config.model_dump() | {"database_url": db.url}))  # pyright: ignore[reportCallIssue]
    monkeypatch.setattr("app.api.creator_auth.get_settings", lambda: config)

    async def dependency() -> AsyncIterator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    app.dependency_overrides[get_session] = dependency
    app.dependency_overrides[get_settings] = lambda: config
    assert config.web_origin is not None
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://creator.example"
        ) as client:
            path = "/api/v1/auth/session"
            token = issue_creator_token(pb.creator.id, config)
            assert (
                await client.get(path, headers={"Authorization": f"Bearer {token}"})
            ).status_code == 401
            client.cookies.set("__Host-superapp_session", a.secret)
            headers = {
                "Authorization": f"Bearer {token}",
                "X-Creator-Id": str(pb.creator.id),
                "X-Development-Creator-Id": str(legacy.id),
                "X-Social-Account-Id": str(accounts[1].id),
            }
            bootstrap = await client.get(path, headers=headers)
            assert bootstrap.status_code == 200, bootstrap.text
            assert bootstrap.headers["cache-control"] == "private, no-store"
            data = bootstrap.json()
            assert data["user_id"] == str(a.session.user_id) and data["creator_id"] == str(
                pa.creator.id
            )
            assert set(data) == {
                "user_id",
                "creator_id",
                "display_name",
                "expires_at",
                "csrf_token",
            }
            assert data["csrf_token"] == csrf_token(a.secret) and a.secret not in bootstrap.text
            assert (await client.get(path)).json() == data  # GET neither renews nor changes state.
            # Cookie never grants authority on an existing bearer route.
            assert (await client.get("/api/v1/creator-accounts")).status_code == 401
            response = await client.get(
                "/api/v1/creator-accounts", headers={"Authorization": f"Bearer {token}"}
            )
            assert [r["social_account_id"] for r in response.json()] == [str(accounts[1].id)]
            legacy_token = issue_creator_token(legacy.id, config)
            assert (
                await client.get(
                    "/api/v1/creator-accounts", headers={"Authorization": f"Bearer {legacy_token}"}
                )
            ).status_code == 200
            for mutation in ("logout", "logout-all"):
                for bad in (
                    {},
                    {"Origin": "https://evil.example", "X-CSRF-Token": data["csrf_token"]},
                    {"Origin": config.web_origin},
                    {"Origin": config.web_origin, "X-CSRF-Token": "0" * 64},
                    {"Origin": config.web_origin, "X-CSRF-Token": csrf_token(b.secret)},
                ):
                    response = await client.post(f"/api/v1/auth/{mutation}", headers=bad)
                    assert response.status_code == 403
            good = {"Origin": "https://creator.example", "X-CSRF-Token": data["csrf_token"]}
            response = await client.post("/api/v1/auth/logout", headers=good)
            assert response.status_code == 204
            assert (
                "HttpOnly" in response.headers["set-cookie"]
                and "Max-Age=0" in response.headers["set-cookie"]
            )
            assert (await client.post("/api/v1/auth/logout", headers=good)).status_code == 204
            assert (await client.get(path)).status_code == 401
            await authenticate(db, b)
            # Logout-all exercises CSRF and persistence with multiple sessions for B.
            async with uow(db) as transaction:
                b2 = await IdentityService(transaction.identities).issue_session(b.session.user_id)
                await transaction.commit()
            client.cookies.set("__Host-superapp_session", b.secret)
            response = await client.post(
                "/api/v1/auth/logout-all",
                headers={"Origin": "https://creator.example", "X-CSRF-Token": csrf_token(b.secret)},
            )
            assert response.status_code == 204
            for issued in (b, b2):
                with pytest.raises(AuthenticationFailed):
                    await authenticate(db, issued)
            async with db.sessions() as session:
                assert await session.scalar(select(func.count()).select_from(SocialAccount)) == 2
                assert (
                    await session.scalar(
                        select(Creator.owner_user_id).where(Creator.id == legacy.id)
                    )
                    is None
                )
    finally:
        app.dependency_overrides.clear()


async def test_migration_roundtrip_preserves_legacy_and_guards_identity(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    legacy = uuid4()
    async with db.sessions.begin() as session:
        session.add(Creator(id=legacy, display_name="Legacy"))
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0037_decision_outcomes")
    async with db.sessions() as session:
        assert (
            await session.scalar(
                text("SELECT display_name FROM creators WHERE id=:id"), {"id": legacy}
            )
            == "Legacy"
        )
        assert await session.scalar(text("SELECT to_regclass('users')")) is None
    with migration_url(db.url):
        command.upgrade(alembic_config(), "head")
    async with db.sessions() as session:
        assert (
            await session.scalar(select(Creator.owner_user_id).where(Creator.id == legacy)) is None
        )
        constraints = set(
            await session.scalars(
                text("SELECT conname FROM pg_constraint WHERE conrelid='creators'::regclass")
            )
        )
        assert {"uq_creators_owner_user_id", "fk_creators_owner_user_id_users"} <= constraints
        assert await session.scalar(text("SELECT to_regclass('user_sessions')")) == "user_sessions"
    await signup(db)
    with migration_url(db.url), pytest.raises(RuntimeError, match="cannot downgrade identity"):
        command.downgrade(alembic_config(), "0037_decision_outcomes")
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(m.User)) == 1


async def test_concurrent_unique_creator_owner(isolated_migration_db: MigrationDatabase) -> None:
    db = isolated_migration_db
    async with uow(db) as transaction:
        user = await IdentityService(transaction.identities).create_user()
        await transaction.commit()

    async def create() -> object:
        async with uow(db) as transaction:
            creator = await IdentityService(transaction.identities).create_owned_creator(
                user.id, "Only"
            )
            await transaction.commit()
            return creator

    results = await asyncio.gather(create(), create(), return_exceptions=True)
    assert sum(isinstance(result, IdentityConflict) for result in results) == 1
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Creator)) == 1
        assert await session.scalar(select(Creator.owner_user_id)) == user.id


async def test_logout_all_serializes_with_concurrent_issuance(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    first = await signup(db)
    started = asyncio.Event()

    async def revoke_all() -> None:
        async with uow(db) as transaction:
            started.set()
            await IdentityService(transaction.identities).revoke_all_sessions(first.session.user_id)
            await transaction.commit()

    async with uow(db) as transaction:
        second = await IdentityService(transaction.identities).issue_session(first.session.user_id)
        task = asyncio.create_task(revoke_all())
        await started.wait()
        # Issuance owns the User lock until commit; logout-all then sees both rows.
        await transaction.commit()
        await task
    for issued in (first, second):
        with pytest.raises(AuthenticationFailed):
            await authenticate(db, issued)


async def test_explicit_dev_cookie_api_boundary(isolated_migration_db: MigrationDatabase) -> None:
    db = isolated_migration_db
    issued = await signup(db)
    config = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        environment="development",
        session_dev_cookie_enabled=True,
        web_origin="http://localhost:3000",
        database_url=db.url,
    )

    async def dependency() -> AsyncIterator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    app.dependency_overrides[get_session] = dependency
    app.dependency_overrides[get_settings] = lambda: config
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://localhost:3000"
        ) as client:
            client.cookies.set("__Host-superapp_session", issued.secret)
            assert (await client.get("/api/v1/auth/session")).status_code == 401
            client.cookies.set("superapp_session_dev", issued.secret)
            assert (await client.get("/api/v1/auth/session")).status_code == 200
            assert (await client.post("/api/v1/auth/logout")).status_code == 403
            response = await client.post(
                "/api/v1/auth/logout",
                headers={
                    "Origin": "http://localhost:3000",
                    "X-CSRF-Token": csrf_token(issued.secret),
                },
            )
            assert response.status_code == 204
            cookie = response.headers["set-cookie"]
            assert cookie.startswith("superapp_session_dev=")
            assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Secure" not in cookie
    finally:
        app.dependency_overrides.clear()
