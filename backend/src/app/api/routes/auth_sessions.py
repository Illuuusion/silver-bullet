"""Minimal session projection and logout; no public issuance or email endpoints."""

from contextlib import suppress
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from app.api.session_auth import (
    EndUserSessionsDependency,
    IdentityServiceDependency,
    SessionCreator,
    SessionMutation,
    clear_session_cookie,
    csrf_bootstrap,
    request_session_secret,
    validate_csrf,
    validate_origin,
)
from app.config import Settings, get_settings
from app.identity.contracts import AuthenticationFailed

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
SettingsDependency = Annotated[Settings, Depends(get_settings)]


class SessionProjection(BaseModel):
    user_id: UUID
    creator_id: UUID
    display_name: str
    expires_at: datetime
    csrf_token: str


@router.get("/session", response_model=SessionProjection)
async def session_bootstrap(
    request: Request,
    principal: SessionCreator,
    settings: SettingsDependency,
) -> SessionProjection:
    return SessionProjection(
        user_id=principal.principal.user.id,
        creator_id=principal.creator.id,
        display_name=principal.creator.display_name,
        expires_at=principal.principal.session.expires_at,
        csrf_token=csrf_bootstrap(request, settings),
    )


@router.post("/logout", status_code=204)
async def logout(
    request: Request,
    settings: SettingsDependency,
    service: IdentityServiceDependency,
    commands: EndUserSessionsDependency,
) -> Response:
    # Origin is required even when logout is already complete. An invalid/revoked
    # cookie grants no authority and can be safely cleared without a state write.
    validate_origin(request, settings)
    secret = request_session_secret(request, settings)
    try:
        principal = await service.authenticate_session(secret)
    except AuthenticationFailed:
        principal = None
    if principal is not None:
        validate_csrf(request, principal)
        # Concurrent revocation or an out-of-profile principal grants no write.
        with suppress(AuthenticationFailed):
            await commands.current(principal)
    response = Response(status_code=204)
    clear_session_cookie(response, settings)
    return response


@router.post("/logout-all", status_code=204)
async def logout_all(
    principal: SessionMutation,
    settings: SettingsDependency,
    commands: EndUserSessionsDependency,
) -> Response:
    try:
        await commands.all(principal)
    except AuthenticationFailed:
        raise HTTPException(401, "Authentication required") from None
    response = Response(status_code=204)
    clear_session_cookie(response, settings)
    return response
