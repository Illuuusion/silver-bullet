"""Least-privilege logout, proof isolation and ordered issuance on disposable PG."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.identity.application import IdentityService
from app.identity.contracts import AuthenticationFailed, IssuedSession
from app.identity.security import csrf_token
from app.infrastructure.persistence.session_revocation import ReadOnlySessionCommands
from session_revocation_database import install, uninstall
from test_identity_integration import authenticate, signup, uow
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def wait_for_lock(db: MigrationDatabase, task: asyncio.Task[object]) -> None:
    async with asyncio.timeout(10):
        while True:
            assert not task.done(), "Operation should wait for the shared User row lock"
            async with db.sessions() as session:
                if await session.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                        "AND wait_event_type='Lock'"
                    )
                ):
                    return
            await asyncio.sleep(0.01)


async def test_proof_bound_revocation_permissions_and_issuance_order(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    owner, foreign = await signup(db), await signup(db, "foreign@example.com")
    principal = await authenticate(db, owner)
    now = datetime.now(UTC)
    async with db.sessions.begin() as session:
        for n, issued in enumerate((owner, foreign)):
            await session.execute(
                text(
                    "INSERT INTO pilot_access(user_id,handle,invite_digest,expires_at,redeemed_at) "
                    "VALUES (:user,:handle,:digest,:expires,:now)"
                ),
                {
                    "user": issued.session.user_id,
                    "handle": f"synthetic-{n}",
                    "digest": str(n) * 64,
                    "expires": now + timedelta(days=1),
                    "now": now,
                },
            )
    engine, reader, revoker = await install(db, owner.session.user_id)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def revoke(issued: IssuedSession, all_sessions: bool = True) -> None:
        async with sessions() as session:
            commands = ReadOnlySessionCommands(session, issued.secret, csrf_token(issued.secret))
            await (commands.all(principal) if all_sessions else commands.current(principal))

    async def issue() -> IssuedSession:
        async with uow(db) as transaction:
            issued = await IdentityService(transaction.identities).issue_session(
                owner.session.user_id
            )
            await transaction.commit()
            return issued

    async def denied(query: str, params: dict[str, object] | None = None) -> None:
        with pytest.raises(DBAPIError) as error:
            async with sessions.begin() as session:
                await session.execute(text(query), params or {})
        assert getattr(error.value.orig, "sqlstate", None) == "42501"

    try:
        for query in [
            "UPDATE users SET status=status WHERE false",
            "SELECT id FROM users WHERE false FOR UPDATE",
            "UPDATE user_sessions SET revoked_at=NULL WHERE false",
            "UPDATE user_sessions SET expires_at=expires_at WHERE false",
            "INSERT INTO user_sessions SELECT * FROM user_sessions WHERE false",
            "DELETE FROM user_sessions WHERE false",
            "UPDATE studio_notes SET version=version WHERE false",
            "INSERT INTO outbox_events SELECT * FROM outbox_events WHERE false",
            "SELECT * FROM vault_secrets LIMIT 0",
            "SELECT * FROM login_challenges LIMIT 0",
            "CREATE TEMP TABLE users(id uuid)",
            f"SET ROLE {revoker}",
            "CREATE FUNCTION sb_session_control.shadow() RETURNS int LANGUAGE sql AS 'SELECT 1'",
        ]:
            await denied(query)
        async with sessions() as session:
            # No PUBLIC invocation even if schema USAGE were accidentally added.
            assert not await session.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_proc p, aclexplode(p.proacl) a "
                    "WHERE p.oid='sb_session_control.revoke(text,text,boolean)'::regprocedure "
                    "AND a.grantee=0 AND a.privilege_type='EXECUTE')"
                )
            )
            assert (
                await session.scalar(
                    text(
                        "SELECT proconfig::text FROM pg_proc "
                        "WHERE oid='sb_session_control.revoke(text,text,boolean)'::regprocedure"
                    )
                )
                == '{"search_path=pg_catalog, pg_temp"}'
            )
        for secret, csrf in [
            (foreign.secret, csrf_token(foreign.secret)),
            (owner.session.secret_digest, csrf_token(owner.secret)),
            (owner.secret, csrf_token(foreign.secret)),
            ("x" * 43, csrf_token(owner.secret)),
        ]:
            await denied(
                "SELECT sb_session_control.revoke(:secret,:csrf,true)",
                {"secret": secret, "csrf": csrf},
            )
        with pytest.raises(DBAPIError) as isolation_error:
            async with sessions.begin() as session:
                await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
                await session.execute(
                    text("SELECT sb_session_control.revoke(:secret,:csrf,true)"),
                    {"secret": owner.secret, "csrf": csrf_token(owner.secret)},
                )
        assert getattr(isolation_error.value.orig, "sqlstate", None) == "42501"
        await authenticate(db, foreign)
        second = await issue()
        await revoke(owner, False)
        with pytest.raises(AuthenticationFailed):
            await authenticate(db, owner)
        await authenticate(db, second)

        # Issuance wins the lock first: logout-all waits, then revokes its new session.
        async with uow(db) as transaction:
            before = await IdentityService(transaction.identities).issue_session(
                owner.session.user_id
            )
            pending = asyncio.create_task(revoke(second))
            try:
                await wait_for_lock(db, pending)
                await transaction.commit()
                await pending
            finally:
                if not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
        for issued in (owner, second, before):
            with pytest.raises(AuthenticationFailed):
                await authenticate(db, issued)
        await denied(
            "SELECT sb_session_control.revoke(:secret,:csrf,true)",
            {"secret": second.secret, "csrf": csrf_token(second.secret)},
        )

        # Revocation wins first: issuance waits until commit and creates a live session after it.
        current = await issue()
        async with sessions() as session:
            await session.execute(text("SET search_path=pg_temp, public"))
            await session.execute(
                text("SELECT sb_session_control.revoke(:secret,:csrf,true)"),
                {"secret": current.secret, "csrf": csrf_token(current.secret)},
            )
            pending_issue = asyncio.create_task(issue())
            try:
                await wait_for_lock(db, pending_issue)
                await session.commit()
                after = await pending_issue
            finally:
                if not pending_issue.done():
                    pending_issue.cancel()
                    await asyncio.gather(pending_issue, return_exceptions=True)
        with pytest.raises(AuthenticationFailed):
            await authenticate(db, current)
        await authenticate(db, after)
        await authenticate(db, foreign)

        # Disable while revocation waits: revalidation after the lock denies the stale proof.
        async with db.sessions.begin() as session:
            await session.execute(
                text("UPDATE users SET status='disabled' WHERE id=:id"),
                {"id": owner.session.user_id},
            )
            waiting = asyncio.create_task(revoke(after))
            try:
                await wait_for_lock(db, waiting)
                await session.commit()
                with pytest.raises(AuthenticationFailed):
                    await waiting
            finally:
                if not waiting.done():
                    waiting.cancel()
                    await asyncio.gather(waiting, return_exceptions=True)
        async with db.sessions() as session:
            assert (
                await session.scalar(
                    text("SELECT revoked_at FROM user_sessions WHERE id=:id"),
                    {"id": after.session.id},
                )
                is None
            )
        await authenticate(db, foreign)
    finally:
        await uninstall(db, engine, reader, revoker)
