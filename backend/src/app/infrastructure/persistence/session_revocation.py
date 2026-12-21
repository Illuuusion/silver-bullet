"""Proof-bound logout for the separately provisioned read-only database role."""

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.contracts import AuthenticatedCreator, AuthenticationFailed


class ReadOnlySessionCommands:
    def __init__(self, session: AsyncSession, secret: str, csrf: str) -> None:
        self.session, self._secret, self._csrf = session, secret, csrf

    async def _revoke(self, *, all_sessions: bool) -> None:
        # Bound parameters must never be logged. The function independently validates
        # live session + CSRF + configured owner; no user/session target is accepted.
        try:
            await self.session.execute(
                text("SELECT sb_session_control.revoke(:secret, :csrf, :all_sessions)"),
                {"secret": self._secret, "csrf": self._csrf, "all_sessions": all_sessions},
            )
        except DBAPIError as error:
            await self.session.rollback()
            if getattr(error.orig, "sqlstate", None) == "42501":
                raise AuthenticationFailed from None
            raise
        await self.session.commit()

    async def current(self, principal: AuthenticatedCreator) -> None:
        await self._revoke(all_sessions=False)

    async def all(self, principal: AuthenticatedCreator) -> None:
        await self._revoke(all_sessions=True)
