"""Offline admission and atomic manual-code authentication, using normal UserSession."""

import hmac
import re
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.identity.application import IdentityService
from app.identity.contracts import AuthenticationFailed, IssuedSession
from app.identity.security import aware_now, digest, new_secret, valid_secret
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository


def valid_handle(handle: str) -> bool:
    return re.fullmatch(r"[a-z0-9_-]{3,64}", handle) is not None


class PilotAccess:
    def __init__(self, sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self.sessions = sessions

    async def provision(self, handle: str) -> str:
        """Offline only. Always allocate a new owner and synthetic account."""
        return await self._provision(handle, real_user=False)

    async def provision_real(self, handle: str) -> str:
        """Offline only. One invitation, no social identity, fixtures or issued session."""
        return await self._provision(handle, real_user=True)

    async def _provision(self, handle: str, *, real_user: bool) -> str:
        if not valid_handle(handle):
            raise ValueError("Invalid pilot handle")
        secret = new_secret()
        async with self.sessions.begin() as session:
            if real_user:
                await session.execute(text("SELECT pg_advisory_xact_lock(3019593311736459)"))
                if await session.scalar(text("SELECT count(*) FROM users")) != 0:
                    raise ValueError("Real-user pilot admits exactly one user")
            service = IdentityService(SqlAlchemyIdentityRepository(session))
            user = await service.create_user()
            user_id = user.id
            creator = await service.create_owned_creator(
                user_id, "Creator" if real_user else f"Synthetic {handle}"
            )
            if not real_user:
                from app.infrastructure.persistence.pilot_fixture import seed_pilot_account

                await seed_pilot_account(session, creator.id)
                await service.repository.save_onboarding(
                    user_id, creator.display_name, "en", aware_now()
                )
            await session.execute(
                text("""INSERT INTO pilot_access(user_id, handle, invite_digest, expires_at)
                    VALUES (:user, :handle, :digest, :expires)"""),
                dict(
                    user=user_id,
                    handle=handle,
                    digest=digest("pilot-invite", secret),
                    expires=aware_now() + timedelta(hours=24),
                ),
            )
        return secret

    async def authenticate(
        self, handle: str, secret: str, *, redeem: bool
    ) -> tuple[IssuedSession, str | None]:
        if not valid_handle(handle) or not valid_secret(secret):
            raise AuthenticationFailed
        async with self.sessions.begin() as session:
            # Same User lock as issue_session/logout-all/disable, before access row.
            user_id = await session.scalar(
                text("SELECT user_id FROM pilot_access WHERE handle=:handle"), {"handle": handle}
            )
            service = IdentityService(SqlAlchemyIdentityRepository(session))
            if user_id is None:
                # Still compute a purpose-separated digest on unknown identities.
                hmac.compare_digest(digest("pilot-login", secret), "0" * 64)
                raise AuthenticationFailed
            await service.repository.get_user(user_id, lock=True)
            row = (
                (
                    await session.execute(
                        text("SELECT * FROM pilot_access WHERE user_id=:user FOR UPDATE"),
                        {"user": user_id},
                    )
                )
                .mappings()
                .one()
            )
            now = aware_now()
            credential = None
            if row.revoked_at is not None:
                raise AuthenticationFailed
            if redeem:
                if (
                    row.redeemed_at is not None
                    or row.expires_at <= now
                    or not hmac.compare_digest(row.invite_digest, digest("pilot-invite", secret))
                ):
                    raise AuthenticationFailed
                credential = new_secret()
                await session.execute(
                    text("""UPDATE pilot_access SET redeemed_at=:now,
                    credential_digest=:digest WHERE user_id=:user"""),
                    dict(now=now, digest=digest("pilot-login", credential), user=user_id),
                )
            elif (
                row.redeemed_at is None
                or not row.credential_digest
                or not hmac.compare_digest(row.credential_digest, digest("pilot-login", secret))
            ):
                raise AuthenticationFailed
            # A new sign-in replaces all prior sessions, bounding issuance and
            # preventing races from leaving an unlimited set of live sessions.
            await service.revoke_all_sessions(user_id, now)
            issued = await service.issue_session(user_id, now)
            return issued, credential

    async def revoke(self, handle: str, *, disable: bool = False) -> None:
        async with self.sessions.begin() as session:
            user_id = await session.scalar(
                text("SELECT user_id FROM pilot_access WHERE handle=:handle"), {"handle": handle}
            )
            if user_id is None:
                return
            service = IdentityService(SqlAlchemyIdentityRepository(session))
            await service.repository.get_user(user_id, lock=True)
            await service.revoke_all_sessions(user_id)
            await session.execute(
                text("UPDATE pilot_access SET revoked_at=:now WHERE user_id=:user"),
                dict(now=aware_now(), user=user_id),
            )
            if disable:
                await session.execute(
                    text("UPDATE users SET status='disabled', updated_at=:now WHERE id=:user"),
                    dict(now=aware_now(), user=user_id),
                )
