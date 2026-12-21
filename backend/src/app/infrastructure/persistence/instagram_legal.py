"""Restricted post-OAuth capability reuses session expiry/revocation, never app auth.

Its digest namespace cannot authenticate even if copied into the app session cookie.
No additional identity provider, token payload storage or schema is required.
"""

from dataclasses import replace
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.contracts import IssuedSession
from app.identity.models import UserSession
from app.identity.security import digest


async def restrict_to_legal(session: AsyncSession, issued: IssuedSession) -> IssuedSession:
    row = await session.get(UserSession, issued.session.id)
    assert row is not None
    row.secret_digest = digest("instagram-legal", issued.secret)
    row.expires_at = row.authenticated_at + timedelta(minutes=10)
    await session.flush()
    return IssuedSession(
        replace(issued.session, secret_digest=row.secret_digest, expires_at=row.expires_at),
        issued.secret,
    )
