"""Hidden, fail-closed development email-proof replacement."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.api.session_auth import (
    IdentityServiceDependency,
    session_cookie_name,
    set_session_cookie,
    validate_csrf,
    validate_origin,
)
from app.config import Settings, get_settings
from app.identity.contracts import AuthenticationFailed
from app.identity.dev_auth import DevelopmentLogin
from app.infrastructure.persistence.identity import SqlAlchemyIdentityUnitOfWork

router = APIRouter(prefix="/api/v1/auth", include_in_schema=False)


def enabled_settings(settings: Annotated[Settings, Depends(get_settings)]) -> Settings:
    if settings.legal_onboarding_enabled:
        raise HTTPException(404, "Not found")
    if settings.environment != "development" or not settings.dev_auth_bypass_enabled:
        raise HTTPException(404, "Not found")
    return settings


def get_development_login() -> DevelopmentLogin:
    return DevelopmentLogin(SqlAlchemyIdentityUnitOfWork())


@router.get("/dev-login")
async def availability(settings: Annotated[Settings, Depends(enabled_settings)]) -> dict[str, bool]:
    return {"enabled": True}


@router.post("/dev-login", status_code=204)
async def login(
    request: Request,
    settings: Annotated[Settings, Depends(enabled_settings)],
    service: IdentityServiceDependency,
    command: Annotated[DevelopmentLogin, Depends(get_development_login)],
) -> Response:
    validate_origin(request, settings)
    if request.query_params or await request.body():
        raise HTTPException(400, "This action accepts no parameters")
    previous = request.cookies.get(session_cookie_name(settings), "")
    try:
        principal = await service.authenticate_session(previous)
    except AuthenticationFailed:
        principal = None
    if principal is not None:
        validate_csrf(request, principal)
    issued = await command.execute(previous)
    response = Response(status_code=204)
    set_session_cookie(response, issued, settings)
    return response
