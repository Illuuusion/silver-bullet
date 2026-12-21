"""Explicit POST proof completion; GET is deliberately absent from the API."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.api.email_auth import (
    EmailAuthDependency,
    binding_cookie_name,
    clear_binding_cookie,
    set_binding_cookie,
)
from app.api.session_auth import session_cookie_name, set_session_cookie, validate_origin
from app.config import Settings, get_settings
from app.identity.contracts import AuthenticationFailed, IdentityConflict
from app.identity.email import AbuseControlUnavailable
from app.identity.legal import LegalAcceptance, LegalUnavailable
from app.identity.security import new_secret, valid_secret
from app.infrastructure.persistence.identity import SqlAlchemyIdentityUnitOfWork

router = APIRouter(prefix="/api/v1/auth/email", tags=["auth"])
SettingsDependency = Annotated[Settings, Depends(get_settings)]
START_RESPONSE = {"message": "If this email can sign in, we sent a link."}


class EmailStart(BaseModel):
    email: str = Field(max_length=254)
    language: Literal["ru", "en"] = "en"


class EmailComplete(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(max_length=256, repr=False)
    legal: LegalAcceptance | None = None


@router.post("/start")
async def start(
    body: EmailStart,
    request: Request,
    settings: SettingsDependency,
    auth: EmailAuthDependency,
) -> Response:
    validate_origin(request, settings)
    if settings.legal_onboarding_enabled:
        raise HTTPException(404, "Instagram sign-in required")
    binding = request.cookies.get(binding_cookie_name(settings), "")
    if not valid_secret(binding):
        binding = new_secret()
    try:
        # ASGI client identity depends on the server's trusted-proxy configuration.
        # Normal launchers disable rewriting; Next strips client-IP headers.
        # The proxy therefore shares a conservative pilot-wide source budget.
        await auth.start(
            body.email, binding, request.client.host if request.client else "unknown", body.language
        )
    except AbuseControlUnavailable:
        raise HTTPException(503, "Sign-in temporarily unavailable. Please try again.") from None
    from starlette.responses import JSONResponse

    response = JSONResponse(START_RESPONSE)
    set_binding_cookie(response, binding, settings)
    return response


@router.post("/complete", status_code=204)
async def complete(
    body: EmailComplete,
    request: Request,
    settings: SettingsDependency,
    auth: EmailAuthDependency,
) -> Response:
    validate_origin(request, settings)
    if settings.legal_onboarding_enabled:
        raise HTTPException(404, "Instagram sign-in required")
    try:
        if isinstance(auth.uow, SqlAlchemyIdentityUnitOfWork):
            auth.uow.legal_acceptance = body.legal
        issued = await auth.complete(
            body.token,
            request.cookies.get(binding_cookie_name(settings), ""),
            request.cookies.get(session_cookie_name(settings), ""),
        )
    except LegalUnavailable:
        raise HTTPException(428, "legal_confirmation_required") from None
    except (AuthenticationFailed, IdentityConflict):
        raise HTTPException(400, "Link unavailable. Request a new link in this browser.") from None
    except AbuseControlUnavailable:
        raise HTTPException(503, "Sign-in temporarily unavailable. Please try again.") from None
    response = Response(status_code=204)
    set_session_cookie(response, issued, settings)
    clear_binding_cookie(response, settings)
    return response
