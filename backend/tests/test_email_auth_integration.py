"""Real PostgreSQL email proof, onboarding and cookie lifecycle contracts."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.email_auth import get_email_auth
from app.api.routes.onboarding import get_onboarding_command
from app.config import Settings, get_settings
from app.creators.models import Creator
from app.identity import models as m
from app.identity.contracts import AuthenticationFailed, IssuedSession
from app.identity.email import EmailAuthentication, EmailPolicy, MailUnavailable, SignInMail
from app.identity.onboarding import CompleteOnboarding
from app.identity.security import aware_now, digest, new_secret
from app.infrastructure.database import get_session
from app.infrastructure.email import CapturingEmailSender
from app.infrastructure.email_dispatch import SignInMailDispatcher, TransactionalSignInMailQueue
from app.infrastructure.persistence.identity import SqlAlchemyIdentityUnitOfWork
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.main import app
from app.social.models import SocialAccount
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
EMAIL = "Case+pilot@example.com"
VAULT_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
POLICY = EmailPolicy(frozenset([EMAIL]), "https://creator.example")


class Limiter:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    async def allow(self, key: str, limit: int, window_seconds: int) -> bool:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key] <= limit


def auth(
    db: MigrationDatabase,
    limiter: Limiter | None = None,
    policy: EmailPolicy = POLICY,
) -> EmailAuthentication:
    uow = SqlAlchemyIdentityUnitOfWork(db.sessions)
    return EmailAuthentication(
        uow,
        TransactionalSignInMailQueue(uow, PostgresEncryptedTokenVault(VAULT_KEY, db.sessions)),
        limiter or Limiter(),
        policy,
    )


async def dispatch_mail(db: MigrationDatabase, mail: CapturingEmailSender) -> None:
    dispatcher = SignInMailDispatcher(
        mail, PostgresEncryptedTokenVault(VAULT_KEY, db.sessions), POLICY, db.sessions
    )
    while await dispatcher.dispatch_once():
        pass


def token(mail: SignInMail) -> str:
    return parse_qs(urlsplit(mail.url).query)["token"][0]


async def counts(db: MigrationDatabase) -> list[int]:
    async with db.sessions() as session:
        return [
            int(await session.scalar(select(func.count()).select_from(model)) or 0)
            for model in (m.User, Creator, m.AuthIdentity, m.UserSession, SocialAccount)
        ]


async def test_concurrent_completions_and_relogin(isolated_migration_db: MigrationDatabase) -> None:
    db, mail, binding = isolated_migration_db, CapturingEmailSender(), new_secret()
    flow = auth(db)
    await flow.start("  Case+pilot@EXAMPLE.COM  ", binding, "peer", "ru")
    await dispatch_mail(db, mail)
    assert await counts(db) == [0, 0, 0, 0, 0]
    proof = token(mail.messages[-1])
    assert mail.messages[-1].url.startswith(POLICY.web_origin + "/auth/email/callback?token=")
    results = await asyncio.gather(
        *(auth(db).complete(proof, binding) for _ in range(4)), return_exceptions=True
    )
    sessions = [value for value in results if isinstance(value, IssuedSession)]
    assert len(sessions) == 1
    assert all(isinstance(value, (IssuedSession, AuthenticationFailed)) for value in results)
    assert await counts(db) == [1, 1, 1, 1, 0]
    first = sessions[0]
    await flow.start(EMAIL, binding, "peer", "en")
    await dispatch_mail(db, mail)
    second = await flow.complete(token(mail.messages[-1]), binding, first.secret)
    assert second.session.user_id == first.session.user_id and second.secret != first.secret
    async with db.sessions() as session:
        old = await session.get(m.UserSession, first.session.id)
        assert old is not None and old.revoked_at is not None
        assert await session.scalar(select(m.AuthIdentity.subject)) == EMAIL
        challenge = await session.scalar(
            select(m.LoginChallenge).where(
                m.LoginChallenge.secret_digest == digest("challenge", proof)
            )
        )
        assert challenge is not None and challenge.consumed_at is not None
        assert challenge.secret_digest != proof and challenge.browser_binding_digest != binding
    assert await counts(db) == [1, 1, 1, 2, 0]


async def test_concurrent_starts_replacement_and_different_browsers(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db, mail, binding = isolated_migration_db, CapturingEmailSender(), new_secret()
    await asyncio.gather(*(auth(db).start(EMAIL, binding, "peer", "en") for _ in range(3)))
    await dispatch_mail(db, mail)
    async with db.sessions() as session:
        rows = list((await session.scalars(select(m.LoginChallenge))).all())
        assert len(rows) == 3 and sum(row.consumed_at is None for row in rows) == 1
        live = next(row for row in rows if row.consumed_at is None)
    for message in mail.messages:
        if digest("challenge", token(message)) != live.secret_digest:
            with pytest.raises(AuthenticationFailed):
                await auth(db).complete(token(message), binding)
    other_binding = new_secret()
    await auth(db).start(EMAIL, other_binding, "peer", "en")
    await dispatch_mail(db, mail)
    proof = next(
        token(message)
        for message in mail.messages
        if digest("challenge", token(message)) == live.secret_digest
    )
    a, b = await asyncio.gather(
        auth(db).complete(proof, binding),
        auth(db).complete(token(mail.messages[-1]), other_binding),
    )
    assert a.session.user_id == b.session.user_id
    assert await counts(db) == [1, 1, 1, 2, 0]


async def test_expiry_replay_wrong_browser_malformed_and_allowlist_recheck(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db, mail, binding = isolated_migration_db, CapturingEmailSender(), new_secret()
    flow = auth(db)
    await flow.start(EMAIL, binding, "peer", "en")
    await dispatch_mail(db, mail)
    proof = token(mail.messages[-1])
    for bad_token, bad_binding in [(proof, new_secret()), ("bad", binding), (proof, "")]:
        with pytest.raises(AuthenticationFailed):
            await flow.complete(bad_token, bad_binding)
    with pytest.raises(AuthenticationFailed):
        await auth(db, policy=replace(POLICY, allowlist=frozenset())).complete(proof, binding)
    async with db.sessions.begin() as session:
        await session.execute(
            update(m.LoginChallenge).values(
                created_at=datetime.now(UTC) - timedelta(minutes=20),
                expires_at=datetime.now(UTC) - timedelta(minutes=10),
            )
        )
    with pytest.raises(AuthenticationFailed):
        await flow.complete(proof, binding)
    assert await counts(db) == [0, 0, 0, 0, 0]


async def test_disabled_user_blocks_start_completion_and_live_session(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db, mail, binding = isolated_migration_db, CapturingEmailSender(), new_secret()
    flow = auth(db)
    await flow.start(EMAIL, binding, "peer", "en")
    await dispatch_mail(db, mail)
    issued = await flow.complete(token(mail.messages[-1]), binding)
    await flow.start(EMAIL, binding, "peer", "en")
    await dispatch_mail(db, mail)
    proof = token(mail.messages[-1])
    async with db.sessions.begin() as session:
        await session.execute(update(m.User).values(status="disabled"))
    with pytest.raises(AuthenticationFailed):
        await flow.complete(proof, binding)
    await flow.start(EMAIL, binding, "peer", "en")
    await dispatch_mail(db, mail)
    assert len(mail.messages) == 2 and await counts(db) == [1, 1, 1, 1, 0]
    from app.identity.application import IdentityService
    from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository

    async with db.sessions() as session:
        with pytest.raises(AuthenticationFailed):
            await IdentityService(SqlAlchemyIdentityRepository(session)).authenticate_session(
                issued.secret
            )


class FailingMail(CapturingEmailSender):
    async def send(self, mail: SignInMail) -> None:
        raise MailUnavailable


async def test_delivery_failure_committed_challenge_and_retry(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db, binding = isolated_migration_db, new_secret()
    await auth(db).start(EMAIL, binding, "peer", "en")
    await dispatch_mail(db, FailingMail())
    assert await counts(db) == [0, 0, 0, 0, 0]
    async with db.sessions() as session:
        old = await session.scalar(select(m.LoginChallenge))
        assert old is not None and old.consumed_at is None
        old_id = old.id
    mail = CapturingEmailSender()
    await auth(db).start(EMAIL, binding, "peer", "en")
    await dispatch_mail(db, mail)
    async with db.sessions() as session:
        old = await session.get(m.LoginChallenge, old_id)
        assert old is not None and old.consumed_at is not None
    await auth(db).complete(token(mail.messages[-1]), binding)
    assert await counts(db) == [1, 1, 1, 1, 0]


async def test_http_enumeration_csrf_onboarding_refresh_logout_and_relogin(
    isolated_migration_db: MigrationDatabase,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db, mail = isolated_migration_db, CapturingEmailSender()
    flow = auth(db, policy=replace(POLICY, email_limit=100, source_limit=100))
    config = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        web_origin=POLICY.web_origin,
        pilot_email_allowlist=[EMAIL],
        token_vault_master_key=VAULT_KEY,
    )  # pyright: ignore[reportCallIssue]

    async def dependency() -> AsyncIterator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    app.dependency_overrides[get_session] = dependency
    app.dependency_overrides[get_settings] = lambda: config
    app.dependency_overrides[get_email_auth] = lambda: flow
    app.dependency_overrides[get_onboarding_command] = lambda: CompleteOnboarding(
        SqlAlchemyIdentityUnitOfWork(db.sessions)
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=POLICY.web_origin
        ) as client:
            headers = {"Origin": POLICY.web_origin}
            assert (await client.get("/api/v1/onboarding")).status_code == 401
            assert (
                await client.post("/api/v1/auth/email/start", json={"email": EMAIL})
            ).status_code == 403
            responses: list[tuple[int, object]] = []
            for email in ("notallowed@example.com", "bad-email", EMAIL):
                response = await client.post(
                    "/api/v1/auth/email/start", json={"email": email}, headers=headers
                )
                responses.append((response.status_code, response.json()))
                assert (
                    "HttpOnly" in response.headers["set-cookie"]
                    and "Secure" in response.headers["set-cookie"]
                )
            assert responses[0] == responses[1] == responses[2]
            await dispatch_mail(db, mail)
            proof = token(mail.messages[-1])
            # Mail-scanner GETs grant no authority, including replayed GETs.
            for _ in range(3):
                assert (
                    await client.get("/api/v1/auth/email/complete", params={"token": proof})
                ).status_code == 405
                assert (await client.get("/api/v1/auth/session")).status_code == 401
            async with db.sessions() as session:
                assert await session.scalar(select(m.LoginChallenge.consumed_at)) is None
            # Cross-device with no cookie fails, then same-browser proof still works.
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url=POLICY.web_origin
            ) as other:
                assert (
                    await other.post(
                        "/api/v1/auth/email/complete", json={"token": proof}, headers=headers
                    )
                ).status_code == 400
            assert (
                await client.post("/api/v1/auth/email/complete", json={"token": proof})
            ).status_code == 403
            response = await client.post(
                "/api/v1/auth/email/complete", json={"token": proof}, headers=headers
            )
            assert response.status_code == 204
            assert "__Host-superapp_session=" in response.headers["set-cookie"]
            assert "__Host-superapp_binding" not in client.cookies
            assert (
                await client.post(
                    "/api/v1/auth/email/complete", json={"token": proof}, headers=headers
                )
            ).status_code == 400
            bootstrap = (await client.get("/api/v1/auth/session")).json()
            assert (await client.get("/api/v1/auth/session")).json() == bootstrap
            onboarding = (await client.get("/api/v1/onboarding")).json()
            assert onboarding["onboarding_completed_at"] is None
            body = {
                "display_name": "  Pilot  ",
                "preferred_language": "ru",
                "user_id": "foreign",
                "creator_id": "foreign",
            }
            assert (
                await client.post("/api/v1/onboarding", json=body, headers=headers)
            ).status_code == 403
            mutations = headers | {"X-CSRF-Token": bootstrap["csrf_token"]}
            for name, locale in [(" ", "en"), ("a" * 101, "en"), ("a", "de"), ("a\u0000", "en")]:
                assert (
                    await client.post(
                        "/api/v1/onboarding",
                        json={"display_name": name, "preferred_language": locale},
                        headers=mutations,
                    )
                ).status_code == 422
            completed = (
                await client.post("/api/v1/onboarding", json=body, headers=mutations)
            ).json()
            assert completed["display_name"] == "Pilot" and completed["preferred_language"] == "ru"
            assert completed["onboarding_completed_at"] is not None
            assert (
                await client.post("/api/v1/onboarding", json=body, headers=mutations)
            ).json() == completed
            assert (await client.get("/api/v1/onboarding")).json() == completed
            assert await counts(db) == [1, 1, 1, 1, 0]
            assert (await client.post("/api/v1/auth/logout", headers=mutations)).status_code == 204
            assert (await client.get("/api/v1/auth/session")).status_code == 401
            known = await client.post(
                "/api/v1/auth/email/start", json={"email": EMAIL}, headers=headers
            )
            assert (known.status_code, known.json()) == responses[0]
            await dispatch_mail(db, mail)
            await client.post(
                "/api/v1/auth/email/complete",
                json={"token": token(mail.messages[-1])},
                headers=headers,
            )
            restored = (await client.get("/api/v1/auth/session")).json()
            assert (
                restored["creator_id"] == bootstrap["creator_id"]
                and restored["user_id"] == bootstrap["user_id"]
            )
            assert restored["csrf_token"] != bootstrap["csrf_token"]
            assert (await client.get("/api/v1/onboarding")).json() == completed
            assert (
                await client.post(
                    "/api/v1/auth/logout-all",
                    headers=headers | {"X-CSRF-Token": restored["csrf_token"]},
                )
            ).status_code == 204
            assert (await client.get("/api/v1/auth/session")).status_code == 401
            async with db.sessions.begin() as session:
                await session.execute(update(m.User).values(status="disabled"))
            disabled = await client.post(
                "/api/v1/auth/email/start", json={"email": EMAIL}, headers=headers
            )
            assert (disabled.status_code, disabled.json()) == responses[0]
            assert proof not in caplog.text and token(mail.messages[-1]) not in caplog.text
    finally:
        app.dependency_overrides.clear()


async def test_email_and_source_limits_uniform(isolated_migration_db: MigrationDatabase) -> None:
    db, mail, limiter, binding = (
        isolated_migration_db,
        CapturingEmailSender(),
        Limiter(),
        new_secret(),
    )
    flow = auth(db, limiter, replace(POLICY, email_limit=1, source_limit=3))
    await flow.start(EMAIL, binding, "peer", "en")
    await dispatch_mail(db, mail)
    await flow.start(EMAIL, binding, "other-peer", "en")
    await dispatch_mail(db, mail)
    assert len(mail.messages) == 1
    await flow.start("disallowed@example.com", binding, "peer", "en")
    await dispatch_mail(db, mail)
    await flow.start("another@example.com", binding, "peer", "en")
    await dispatch_mail(db, mail)
    await flow.start(EMAIL, binding, "peer", "en")
    await dispatch_mail(db, mail)
    assert len(mail.messages) == 1
    proof = token(mail.messages[-1])
    restricted = auth(db, limiter, replace(POLICY, complete_limit=1))
    with pytest.raises(AuthenticationFailed):
        await restricted.complete(proof, new_secret())
    with pytest.raises(AuthenticationFailed):
        await restricted.complete(proof, binding)


async def test_mail_runs_after_commit_with_no_open_transaction(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from typing import cast

    from sqlalchemy.pool import QueuePool

    db = isolated_migration_db

    class ObservingMail(CapturingEmailSender):
        async def send(self, mail: SignInMail) -> None:
            assert cast(QueuePool, db.engine.sync_engine.pool).checkedout() == 0
            async with db.sessions() as session:
                assert await session.scalar(select(func.count()).select_from(m.LoginChallenge)) == 1
            assert await counts(db) == [0, 0, 0, 0, 0]
            await super().send(mail)

    mail = ObservingMail()
    await auth(db).start(EMAIL, new_secret(), "peer", "en")
    await dispatch_mail(db, mail)
    assert len(mail.messages) == 1


async def test_onboarding_migration_roundtrip_and_loss_guard(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from uuid import uuid4

    from alembic import command
    from alembic.script import ScriptDirectory
    from sqlalchemy import text

    from test_media_analysis_artifacts_integration import alembic_config, migration_url

    db, legacy = isolated_migration_db, uuid4()
    async with db.sessions.begin() as session:
        session.add(Creator(id=legacy, display_name="Legacy"))
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0038_identity_sessions")
        command.upgrade(alembic_config(), "head")
    async with db.sessions() as session:
        row = await session.get(Creator, legacy)
        assert row is not None and row.owner_user_id is None
        assert row.display_name == "Legacy" and row.preferred_language == "en"
        assert row.onboarding_completed_at is None
    mail, binding = CapturingEmailSender(), new_secret()
    await auth(db).start(EMAIL, binding, "peer", "en")
    await dispatch_mail(db, mail)
    issued = await auth(db).complete(token(mail.messages[-1]), binding)
    await CompleteOnboarding(SqlAlchemyIdentityUnitOfWork(db.sessions)).execute(
        issued.secret, "Pilot", "ru"
    )
    with migration_url(db.url), pytest.raises(RuntimeError, match="onboarding data"):
        command.downgrade(alembic_config(), "0038_identity_sessions")
    async with db.sessions() as session:
        assert (
            await session.scalar(text("SELECT version_num FROM alembic_version"))
            == ScriptDirectory.from_config(alembic_config()).get_current_head()
        )


async def test_start_response_never_waits_for_network_mail(
    isolated_migration_db: MigrationDatabase,
) -> None:
    """A gated provider proves response independence, without constant-time assertions."""
    db, mail, binding = isolated_migration_db, CapturingEmailSender(), new_secret()
    flow = auth(db, policy=replace(POLICY, email_limit=100, source_limit=100))
    await flow.start(EMAIL, binding, "peer", "en")
    await dispatch_mail(db, mail)
    await flow.complete(token(mail.messages[-1]), binding)
    config = Settings(_env_file=None, web_origin=POLICY.web_origin)  # pyright: ignore[reportCallIssue]
    app.dependency_overrides[get_settings] = lambda: config
    app.dependency_overrides[get_email_auth] = lambda: flow

    class GatedMail(CapturingEmailSender):
        def __init__(self) -> None:
            super().__init__()
            self.started, self.release = asyncio.Event(), asyncio.Event()

        async def send(self, mail: SignInMail) -> None:
            assert isinstance(flow.uow, SqlAlchemyIdentityUnitOfWork)
            assert flow.uow.session is None
            self.started.set()
            await self.release.wait()
            await super().send(mail)

    gate = GatedMail()
    dispatcher = SignInMailDispatcher(
        gate, PostgresEncryptedTokenVault(VAULT_KEY, db.sessions), POLICY, db.sessions
    )
    pending: asyncio.Task[bool] | None = None
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=POLICY.web_origin
        ) as client:

            async def start(email: str) -> tuple[int, object]:
                response = await asyncio.wait_for(
                    client.post(
                        "/api/v1/auth/email/start",
                        json={"email": email},
                        headers={"Origin": POLICY.web_origin},
                    ),
                    timeout=1,
                )
                return response.status_code, response.json()

            existing = await start(EMAIL)
            assert not gate.started.is_set()  # Response returned before provider was even invoked.
            pending = asyncio.create_task(dispatcher.dispatch_once())
            await asyncio.wait_for(gate.started.wait(), timeout=1)
            unknown = await start(EMAIL.replace("Case+pilot", "disallowed"))
            # Unknown admitted mailbox follows the same public path while provider is blocked.
            unknown_policy = replace(
                flow.policy, allowlist=flow.policy.allowlist | {"new@example.com"}
            )
            flow.policy = unknown_policy
            admitted = await start("new@example.com")
            async with db.sessions.begin() as session:
                await session.execute(update(m.User).values(status="disabled"))
            disabled = await start(EMAIL)
            assert existing == unknown == admitted == disabled
            assert not pending.done() and not gate.messages
            assert await counts(db) == [1, 1, 1, 1, 0]  # Start never creates users.
    finally:
        gate.release.set()
        if pending is not None:
            await pending
        app.dependency_overrides.clear()


async def test_duplicate_json_rejected_before_any_auth_state_change(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db, mail, binding = isolated_migration_db, CapturingEmailSender(), new_secret()
    flow = auth(db)
    await flow.start(EMAIL, binding, "peer", "en")
    await dispatch_mail(db, mail)
    proof = token(mail.messages[-1])
    config = Settings(_env_file=None, web_origin=POLICY.web_origin)  # pyright: ignore[reportCallIssue]
    app.dependency_overrides[get_settings] = lambda: config
    app.dependency_overrides[get_email_auth] = lambda: flow
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=POLICY.web_origin
        ) as client:
            client.cookies.set("__Host-superapp_binding", binding)
            headers = {"Origin": POLICY.web_origin, "Content-Type": "application/json"}
            for body in (
                '{"token":"invalid","token":"' + proof + '"}',
                '{"token":"' + proof + '","token":"invalid"}',
                '{"token":"' + proof + '","extra":1,"extra":2}',
                '{"token":"' + proof + '","to\\u006ben":"invalid"}',
                '{"token":',
            ):
                response = await client.post(
                    "/api/v1/auth/email/complete", content=body, headers=headers
                )
                assert response.status_code == 400 and "set-cookie" not in response.headers
                assert proof not in response.text
                assert await counts(db) == [0, 0, 0, 0, 0]
                async with db.sessions() as session:
                    assert await session.scalar(select(m.LoginChallenge.consumed_at)) is None
            assert (
                await client.post(
                    "/api/v1/auth/email/complete",
                    json={"token": proof},
                    headers=headers,
                )
            ).status_code == 204
            assert await counts(db) == [1, 1, 1, 1, 0]
    finally:
        app.dependency_overrides.clear()


async def test_mail_intent_atomic_durable_bounded_and_encrypted(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from app.infrastructure.email_dispatch import MAIL_REQUESTED, MAX_ATTEMPTS
    from app.infrastructure.persistence.runtime_state import OutboxEvent, VaultSecret

    db, mail, binding = isolated_migration_db, FailingMail(), new_secret()
    flow = auth(db)
    await flow.start(EMAIL, binding, "peer", "en")
    assert not mail.messages
    async with db.sessions() as session:
        event = await session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_type == MAIL_REQUESTED)
        )
        assert event is not None and set(event.payload) == {"mail_reference"}
        secret = await session.scalar(select(VaultSecret))
        assert secret is not None and EMAIL.encode() not in secret.ciphertext
        assert await session.scalar(select(func.count()).select_from(m.LoginChallenge)) == 1
    # New dispatcher instances recover committed work, including after failed delivery.
    for _ in range(MAX_ATTEMPTS):
        dispatcher = SignInMailDispatcher(
            mail, PostgresEncryptedTokenVault(VAULT_KEY, db.sessions), POLICY, db.sessions
        )
        assert await dispatcher.dispatch_once()
        async with db.sessions.begin() as session:
            # Reset a database-clock deadline on that same clock, without a sleep.
            await session.execute(update(OutboxEvent).values(available_at=func.clock_timestamp()))
    assert not await SignInMailDispatcher(
        mail, PostgresEncryptedTokenVault(VAULT_KEY, db.sessions), POLICY, db.sessions
    ).dispatch_once()
    async with db.sessions() as session:
        event = await session.scalar(select(OutboxEvent))
        secret = await session.scalar(select(VaultSecret))
        assert event is not None and event.attempt_count == MAX_ATTEMPTS
        assert event.dispatched_at is not None and event.last_error == "mail_unavailable"
        assert secret is not None and secret.ciphertext == b"" and secret.deleted_at is not None
    assert await counts(db) == [0, 0, 0, 0, 0]


@pytest.mark.parametrize("reason", ["expired", "removed", "disabled", "replaced"])
async def test_dispatch_suppresses_ineligible_pending_mail(
    isolated_migration_db: MigrationDatabase,
    reason: str,
) -> None:
    from app.infrastructure.persistence.runtime_state import OutboxEvent, VaultSecret

    db, mail, binding = isolated_migration_db, CapturingEmailSender(), new_secret()
    flow = auth(db)
    if reason == "disabled":
        await flow.start(EMAIL, binding, "peer", "en")
        await dispatch_mail(db, mail)
        await flow.complete(token(mail.messages[-1]), binding)
        mail.messages.clear()
    await flow.start(EMAIL, binding, "peer", "en")
    if reason == "expired":
        async with db.sessions.begin() as session:
            await session.execute(
                update(m.LoginChallenge).values(
                    created_at=aware_now() - timedelta(seconds=100),
                    expires_at=aware_now() - timedelta(seconds=1),
                )
            )
    if reason == "disabled":
        async with db.sessions.begin() as session:
            await session.execute(update(m.User).values(status="disabled"))
    if reason == "replaced":
        await flow.start(EMAIL, binding, "peer", "en")
    policy = replace(POLICY, allowlist=frozenset()) if reason == "removed" else POLICY
    dispatcher = SignInMailDispatcher(
        mail, PostgresEncryptedTokenVault(VAULT_KEY, db.sessions), policy, db.sessions
    )
    assert await dispatcher.dispatch_once()
    assert not mail.messages
    async with db.sessions() as session:
        event = await session.scalar(
            select(OutboxEvent).where(
                OutboxEvent.attempt_count == 0,
                OutboxEvent.dispatched_at.is_not(None),
            )
        )
        assert event is not None and event.dispatched_at is not None
        secret = await session.get(VaultSecret, UUID(str(event.payload["mail_reference"])))
        assert secret is not None and secret.ciphertext == b""


async def test_enqueue_failure_rolls_back_challenge_vault_and_intent(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from uuid import UUID

    from app.infrastructure.persistence.runtime_state import OutboxEvent, VaultSecret

    db = isolated_migration_db
    uow = SqlAlchemyIdentityUnitOfWork(db.sessions)

    class FailedQueue(TransactionalSignInMailQueue):
        async def enqueue(self, challenge_id: UUID, mail: SignInMail) -> None:
            await super().enqueue(challenge_id, mail)
            raise RuntimeError("injected staging failure")

    flow = EmailAuthentication(
        uow,
        FailedQueue(uow, PostgresEncryptedTokenVault(VAULT_KEY, db.sessions)),
        Limiter(),
        POLICY,
    )
    with pytest.raises(RuntimeError, match="injected staging failure"):
        await flow.start(EMAIL, new_secret(), "peer", "en")
    async with db.sessions() as session:
        for model in (m.LoginChallenge, OutboxEvent, VaultSecret):
            assert await session.scalar(select(func.count()).select_from(model)) == 0
    assert await counts(db) == [0, 0, 0, 0, 0]


async def test_mail_dispatch_lease_prevents_concurrent_send_and_recovers_after_process_loss(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from app.infrastructure.persistence.runtime_state import OutboxEvent

    db, binding = isolated_migration_db, new_secret()
    await auth(db).start(EMAIL, binding, "peer", "en")
    started = asyncio.Event()

    class BlockedMail(CapturingEmailSender):
        async def send(self, mail: SignInMail) -> None:
            started.set()
            await asyncio.Event().wait()

    worker = SignInMailDispatcher(
        BlockedMail(), PostgresEncryptedTokenVault(VAULT_KEY, db.sessions), POLICY, db.sessions
    )
    claimed = asyncio.create_task(worker.dispatch_once())
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        mail = CapturingEmailSender()
        recovered = SignInMailDispatcher(
            mail, PostgresEncryptedTokenVault(VAULT_KEY, db.sessions), POLICY, db.sessions
        )
        assert not await recovered.dispatch_once() and not mail.messages
    finally:
        claimed.cancel()
        with pytest.raises(asyncio.CancelledError):
            await claimed
    async with db.sessions.begin() as session:
        await session.execute(
            update(OutboxEvent).values(
                claimed_until=aware_now() - timedelta(seconds=1),
            )
        )
    assert await recovered.dispatch_once() and len(mail.messages) == 1
    async with db.sessions() as session:
        event = await session.scalar(select(OutboxEvent))
        assert event is not None and event.attempt_count == 2 and event.dispatched_at is not None
    assert await counts(db) == [0, 0, 0, 0, 0]


async def test_committed_mail_uses_database_availability_clock(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.infrastructure import email_dispatch
    from app.infrastructure.persistence.runtime_state import OutboxEvent

    db, mail, binding = isolated_migration_db, CapturingEmailSender(), new_secret()
    flow = auth(db)
    await flow.start(EMAIL, binding, "peer", "en")
    dispatcher = SignInMailDispatcher(
        mail, PostgresEncryptedTokenVault(VAULT_KEY, db.sessions), POLICY, db.sessions
    )
    # Deterministic Docker/host clock skew, without sleeps or relaxing proof expiry.
    actual_now = email_dispatch.aware_now
    monkeypatch.setattr(email_dispatch, "aware_now", lambda: actual_now() - timedelta(seconds=1))
    assert await dispatcher.dispatch_once()
    assert len(mail.messages) == 1
    old_proof = token(mail.messages[-1])
    await flow.start(EMAIL, binding, "peer", "en")
    assert await dispatcher.dispatch_once()
    assert len(mail.messages) == 2
    with pytest.raises(AuthenticationFailed):
        await flow.complete(old_proof, binding)
    await flow.complete(token(mail.messages[-1]), binding)
    # Scheduled retry work remains unavailable before its actual database deadline.
    await flow.start(EMAIL, binding, "peer", "en")
    async with db.sessions.begin() as session:
        await session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.dispatched_at.is_(None))
            .values(available_at=func.clock_timestamp() + timedelta(seconds=30))
        )
    assert not await dispatcher.dispatch_once()
    assert len(mail.messages) == 2


@pytest.mark.parametrize("host_offset_seconds", [-10, 10], ids=["host-behind", "host-ahead"])
async def test_mail_retry_uses_database_availability_clock(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
    host_offset_seconds: int,
) -> None:
    from app.infrastructure import email_dispatch
    from app.infrastructure.persistence.runtime_state import OutboxEvent, VaultSecret

    db, binding = isolated_migration_db, new_secret()
    await auth(db).start(EMAIL, binding, "peer", "en")
    async with db.sessions() as session:
        database_now = await session.scalar(select(func.clock_timestamp()))
        assert isinstance(database_now, datetime)
    monkeypatch.setattr(
        email_dispatch, "aware_now",
        lambda: database_now + timedelta(seconds=host_offset_seconds),
    )

    class FailThenCapture(CapturingEmailSender):
        calls = 0

        async def send(self, mail: SignInMail) -> None:
            self.calls += 1
            if self.calls <= 2:
                raise MailUnavailable()
            await super().send(mail)

    sender = FailThenCapture()
    for attempt, retry_seconds in [(1, 5), (2, 10)]:
        # New instances also prove restart recovery retains the persisted deadline.
        dispatcher = SignInMailDispatcher(
            sender, PostgresEncryptedTokenVault(VAULT_KEY, db.sessions), POLICY, db.sessions
        )
        async with db.sessions() as session:
            before = await session.scalar(select(func.clock_timestamp()))
            assert isinstance(before, datetime)
        assert await dispatcher.dispatch_once()
        async with db.sessions() as session:
            event = await session.scalar(select(OutboxEvent))
            after = await session.scalar(select(func.clock_timestamp()))
            assert event is not None and isinstance(after, datetime)
            # Bound the deadline by database samples; no host-time tolerance or sleep.
            assert before + timedelta(seconds=retry_seconds) <= event.available_at
            assert event.available_at <= after + timedelta(seconds=retry_seconds)
            assert event.available_at > after
            assert event.attempt_count == attempt and event.last_error == "mail_unavailable"
            assert event.claimed_until is None and event.claim_token is None
            assert event.dispatched_at is None
            secret = await session.scalar(select(VaultSecret))
            assert secret is not None and secret.ciphertext and secret.deleted_at is None
        assert not await dispatcher.dispatch_once()
        assert sender.calls == attempt and not sender.messages
        async with db.sessions.begin() as session:
            await session.execute(update(OutboxEvent).values(available_at=func.clock_timestamp()))

    recovered = SignInMailDispatcher(
        sender, PostgresEncryptedTokenVault(VAULT_KEY, db.sessions), POLICY, db.sessions
    )
    assert await recovered.dispatch_once()
    assert sender.calls == 3 and len(sender.messages) == 1
    assert not await recovered.dispatch_once()
    await auth(db).complete(token(sender.messages[-1]), binding)
