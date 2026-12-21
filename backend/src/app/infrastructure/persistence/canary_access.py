"""Одноразовый pilot proof на disposable-копии; общих write grants нет."""

from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.identity.contracts import AuthenticationFailed, IssuedSession, UserSession
from app.identity.security import csrf_token, new_secret, valid_secret
from app.infrastructure.persistence.pilot_access import valid_handle


class CanaryAccess:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def authenticate(
        self, handle: str, proof: str, binding: str, *, start: bool
    ) -> IssuedSession | None:
        if not valid_handle(handle) or not valid_secret(proof) or not valid_secret(binding):
            raise AuthenticationFailed
        try:
            async with self.sessions.begin() as session:
                params = {"handle": handle, "proof": proof, "binding": binding}
                if start:
                    await session.execute(
                        text("SELECT sb_canary_auth.start(:handle,:proof,:binding)"), params
                    )
                    return None
                secret = new_secret()
                row = (
                    await session.execute(
                        text(
                            "SELECT * FROM sb_canary_auth.complete"
                            "(:handle,:proof,:binding,:secret,:csrf)"
                        ),
                        {**params, "secret": secret, "csrf": csrf_token(secret)},
                    )
                ).mappings().one()
                return IssuedSession(
                    UserSession(
                        cast(UUID, row["id"]), cast(UUID, row["user_id"]),
                        cast(str, row["secret_digest"]), cast(str, row["csrf_secret_digest"]),
                        cast(datetime, row["created_at"]), cast(datetime, row["authenticated_at"]),
                        cast(datetime, row["expires_at"]), cast(datetime | None, row["revoked_at"]),
                    ), secret,
                )
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) == "42501":
                raise AuthenticationFailed from None
            raise
