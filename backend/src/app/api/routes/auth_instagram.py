"""Exact-Origin anonymous start and explicit, browser-bound login completion."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import JSONResponse

from app.api.browser_connections import get_browser_persistence
from app.api.dependencies import get_oauth_state_store
from app.api.instagram_legal import pending_cookie
from app.api.oauth_requests import oauth_body as _body
from app.api.session_auth import (
    clear_session_cookie,
    session_cookie_name,
    set_session_cookie,
    validate_origin,
)
from app.config import Settings, get_settings
from app.identity.contracts import AuthenticationFailed, IdentityConflict
from app.identity.instagram import InstagramAuthentication, InstagramSignupNotEnabled
from app.identity.security import new_secret, valid_secret
from app.infrastructure.persistence.instagram_auth import SqlAlchemyInstagramLoginPersistence
from app.infrastructure.platforms.instagram.oauth import (
    INSTAGRAM_REELS_INSIGHTS_SCOPES,
    InstagramLoginProvider,
    InstagramOAuthConfig,
)
from app.social.application.errors import (
    OAuthProviderError,
    OAuthStateError,
    OAuthStateStoreUnavailableError,
    PersistenceConflictError,
)

router = APIRouter(prefix="/api/v1/auth/instagram", tags=["auth"])
Configuration = Annotated[Settings, Depends(get_settings)]


def instagram_auth_failure(error: Exception) -> HTTPException:
    if isinstance(error, OAuthStateError):
        return HTTPException(400, "invalid_state")
    if isinstance(error, PersistenceConflictError):
        return HTTPException(409, "ownership_conflict")
    if isinstance(error, OAuthProviderError):
        kind = error.kind
        if kind == "missing_profile_permission":
            return HTTPException(400, "permissions_missing")
        if kind in {"identity_mismatch", "malformed_response"}:
            return HTTPException(400, "invalid_identity")
    return HTTPException(503, "provider_unavailable")


def get_instagram_auth(settings: Configuration) -> InstagramAuthentication:
    if not (settings.instagram_auth_enabled and settings.instagram_login_subject_verified):
        raise HTTPException(503, "login_disabled")
    if not (settings.legal_onboarding_enabled or settings.closed_team_test_enabled):
        raise HTTPException(503, "legal_onboarding_unavailable")
    if not settings.instagram_app_id or not settings.instagram_redirect_uri:
        raise HTTPException(503, "Instagram sign-in is unavailable")
    provider = InstagramLoginProvider(InstagramOAuthConfig.from_settings(settings))
    return InstagramAuthentication(
        provider,
        provider,
        get_oauth_state_store(),
        SqlAlchemyInstagramLoginPersistence(get_browser_persistence()),
        issuer=settings.instagram_app_id,
        redirect_uri=settings.instagram_redirect_uri,
        scopes=INSTAGRAM_REELS_INSIGHTS_SCOPES,
        ttl_seconds=settings.oauth_state_ttl_seconds,
        login_enabled=settings.instagram_auth_enabled,
        signup_enabled=settings.instagram_auth_signup_enabled,
    )


Service = Annotated[InstagramAuthentication, Depends(get_instagram_auth)]


def _cookie(settings: Settings) -> str:
    return (
        "superapp_instagram_binding_dev"
        if settings.session_dev_cookie_enabled
        else "__Host-superapp_instagram_binding"
    )


def _binding_cookie(
    response: Response, binding: str, settings: Settings, *, clear: bool = False
) -> None:
    response.set_cookie(
        _cookie(settings),
        binding,
        max_age=0 if clear else settings.oauth_state_ttl_seconds,
        httponly=True,
        secure=not settings.session_dev_cookie_enabled,
        samesite="lax",
        path="/",
    )


@router.get("/availability")
async def availability(settings: Configuration) -> dict[str, bool]:
    return {
        "enabled": settings.instagram_auth_enabled
        and settings.instagram_login_subject_verified
        and (settings.legal_onboarding_enabled or settings.closed_team_test_enabled),
        "development_probe": False,
        "team_test": settings.closed_team_test_enabled,
    }


@router.post("/start")
async def start(request: Request, settings: Configuration, service: Service) -> Response:
    validate_origin(request, settings)
    if request.query_params or await request.body():
        raise HTTPException(400, "This action has no request parameters")
    binding = request.cookies.get(_cookie(settings), "")
    if not valid_secret(binding):
        binding = new_secret()
    try:
        result = await service.start(binding)
    except (OAuthProviderError, OAuthStateStoreUnavailableError) as error:
        raise instagram_auth_failure(error) from None
    response = JSONResponse({"authorization_url": result.authorization_url})
    response.headers["Cache-Control"] = "private, no-store"
    _binding_cookie(response, binding, settings)
    return response


@router.post("/complete")
async def complete(request: Request, settings: Configuration, service: Service) -> Response:
    validate_origin(request, settings)
    body = await _body(request, complete=True)
    try:
        issued = await service.complete(
            body["state"],
            body["code"],
            request.cookies.get(_cookie(settings), ""),
            request.cookies.get(session_cookie_name(settings), ""),
        )
    except InstagramSignupNotEnabled:
        response = JSONResponse({"status": "INSTAGRAM_SIGNUP_NOT_YET_ENABLED"}, status_code=409)
    except (AuthenticationFailed, IdentityConflict, SQLAlchemyError):
        raise HTTPException(400, "session_failed") from None
    except (
        OAuthProviderError,
        OAuthStateError,
        OAuthStateStoreUnavailableError,
        PersistenceConflictError,
    ) as error:
        raise instagram_auth_failure(error) from None
    else:
        response = JSONResponse(
            {
                "authenticated": not issued.legal_required,
                "legal_required": issued.legal_required,
                "instagram_connection": issued.connection_state,
            }
        )
        if issued.legal_required:
            clear_session_cookie(response, settings)
            pending_cookie(response, settings, issued)
        else:
            set_session_cookie(response, issued, settings)
            pending_cookie(response, settings, None)
    response.headers["Cache-Control"] = "private, no-store"
    _binding_cookie(response, "", settings, clear=True)
    return response
