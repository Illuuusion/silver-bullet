"""Post-OAuth cookie boundary. Only legal endpoints may resolve this capability."""

from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.identity.contracts import AuthenticatedCreator, IssuedSession
from app.identity.security import aware_now, digest, valid_secret
from app.infrastructure.database import get_session
from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository


def pending_cookie_name(settings: Settings) -> str:
    return "sb_legal_dev" if settings.session_dev_cookie_enabled else "__Host-sb_legal"


def pending_cookie(response: Response, settings: Settings, issued: IssuedSession | None) -> None:
    response.set_cookie(
        pending_cookie_name(settings),
        issued.secret if issued else "",
        max_age=600 if issued else 0,
        httponly=True,
        secure=not settings.session_dev_cookie_enabled,
        samesite="lax",
        path="/",
    )


async def pending_principal(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AuthenticatedCreator:
    secret = request.cookies.get(pending_cookie_name(settings), "")
    if not settings.legal_onboarding_enabled or not valid_secret(secret):
        raise HTTPException(401, "OAuth verification required")
    principal = await SqlAlchemyIdentityRepository(session).authenticate(
        digest("instagram-legal", secret), aware_now()
    )
    if principal is None:
        raise HTTPException(401, "OAuth verification expired")
    return principal


PendingPrincipal = Annotated[AuthenticatedCreator, Depends(pending_principal)]
