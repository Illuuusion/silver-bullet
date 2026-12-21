"""Cookie-only browser principal. Bearer credentials never override this boundary."""

import hmac
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.identity.application import EndUserSessions, IdentityService
from app.identity.contracts import (
    AuthenticatedCreator,
    AuthenticationFailed,
    IssuedSession,
    SessionCommands,
)
from app.identity.security import csrf_token, digest
from app.infrastructure.database import get_session
from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository


def session_cookie_name(settings: Settings) -> str:
    if settings.canary_auth_enabled:
        return "__Host-sb_canary_session"
    return (
        "superapp_session_dev" if settings.session_dev_cookie_enabled else "__Host-superapp_session"
    )


def set_session_cookie(response: Response, issued: IssuedSession, settings: Settings) -> None:
    response.set_cookie(
        session_cookie_name(settings),
        ("sbcanary1." if settings.canary_auth_enabled else "") + issued.secret,
        expires=issued.session.expires_at,
        httponly=True,
        secure=not settings.session_dev_cookie_enabled,
        samesite="lax",
        path="/",
    )


def request_session_secret(request: Request, settings: Settings) -> str:
    value = request.cookies.get(session_cookie_name(settings), "")
    if settings.canary_auth_enabled:
        return value.removeprefix("sbcanary1.") if value.startswith("sbcanary1.") else ""
    return value


def clear_session_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        session_cookie_name(settings),
        httponly=True,
        secure=not settings.session_dev_cookie_enabled,
        samesite="lax",
        path="/",
    )


def get_identity_service(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> IdentityService:
    return IdentityService(SqlAlchemyIdentityRepository(session))


IdentityServiceDependency = Annotated[IdentityService, Depends(get_identity_service)]


def get_end_user_sessions(
    request: Request,
    service: IdentityServiceDependency,
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> SessionCommands:
    if settings.read_only_enabled:
        from app.infrastructure.persistence.session_revocation import ReadOnlySessionCommands

        return ReadOnlySessionCommands(
            session,
            request_session_secret(request, settings),
            request.headers.get("x-csrf-token", ""),
        )
    return EndUserSessions(service, session)


EndUserSessionsDependency = Annotated[EndUserSessions, Depends(get_end_user_sessions)]


async def get_authenticated_creator(
    request: Request,
    service: IdentityServiceDependency,
    settings: Annotated[Settings, Depends(get_settings)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AuthenticatedCreator:
    secret = request_session_secret(request, settings)
    try:
        principal = await service.authenticate_session(secret)
        if (
            settings.read_only_enabled
            and principal.principal.user.id != settings.creator_studio_owner_id
        ):
            raise AuthenticationFailed
        if settings.canary_auth_enabled and not await session.scalar(
            text("SELECT session_id FROM sb_canary_auth.sessions WHERE session_id=:id"),
            {"id": principal.principal.session.id},
        ):
            raise AuthenticationFailed
        if settings.restricted_pilot_enabled:
            admitted = await session.scalar(
                text(
                    "SELECT user_id FROM pilot_access WHERE user_id=:user "
                    "AND redeemed_at IS NOT NULL AND revoked_at IS NULL"
                ),
                {"user": principal.principal.user.id},
            )
            if admitted is None:
                raise AuthenticationFailed
            from app.infrastructure.pilot_limits import PilotLimits

            key = settings.pilot_rate_key
            assert key is not None
            if not await PilotLimits(key.get_secret_value()).allow(
                "session-identity", str(admitted), 300, 60
            ):
                raise HTTPException(429, "Request unavailable", headers={"Retry-After": "60"})
        if settings.legal_onboarding_enabled and request.url.path not in {
            "/api/v1/auth/session", "/api/v1/auth/logout", "/api/v1/auth/logout-all",
            "/api/v1/auth/legal/status", "/api/v1/auth/legal/accept",
            "/api/v1/auth/legal/consent",
        }:
            from app.infrastructure.persistence.legal import has_current_agreement

            if not await has_current_agreement(session, principal.principal.user.id):
                raise HTTPException(428, "legal_confirmation_required")
        return principal
    except AuthenticationFailed:
        raise HTTPException(401, "Authentication required") from None


SessionCreator = Annotated[AuthenticatedCreator, Depends(get_authenticated_creator)]


def validate_origin(request: Request, settings: Settings) -> None:
    origins = request.headers.getlist("origin")
    if not settings.web_origin or origins != [settings.web_origin]:
        raise HTTPException(403, "Invalid request origin")


def validate_csrf(request: Request, principal: AuthenticatedCreator) -> None:
    tokens = request.headers.getlist("x-csrf-token")
    if (
        len(tokens) != 1
        or len(tokens[0]) != 64
        or not hmac.compare_digest(
            digest("csrf", tokens[0]), principal.principal.session.csrf_secret_digest
        )
    ):
        raise HTTPException(403, "Invalid CSRF token")


async def require_session_mutation(
    request: Request,
    principal: SessionCreator,
    settings: Annotated[Settings, Depends(get_settings)],
) -> AuthenticatedCreator:
    validate_origin(request, settings)
    validate_csrf(request, principal)
    return principal


SessionMutation = Annotated[AuthenticatedCreator, Depends(require_session_mutation)]


def csrf_bootstrap(request: Request, settings: Settings) -> str:
    return csrf_token(request_session_secret(request, settings))
