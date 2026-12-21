"""Development-only explicit browser contract probing; no authentication authority."""

from typing import Annotated, cast

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from starlette.responses import JSONResponse

from app.api.dependencies import get_oauth_state_store
from app.api.oauth_requests import oauth_body, oauth_failure
from app.api.session_auth import validate_origin
from app.config import Settings, get_settings
from app.dev.instagram_contract_probe import InstagramContractProbe
from app.dev.instagram_identity_stability import PrivateDiagnosticStore
from app.identity.security import new_secret, valid_secret
from app.infrastructure.platforms.instagram.contract_probe import InstagramContractProbeProvider
from app.infrastructure.platforms.instagram.oauth import InstagramOAuthConfig
from app.social.application.errors import (
    OAuthProviderError,
    OAuthStateError,
    OAuthStateStoreUnavailableError,
)

router = APIRouter(prefix="/api/v1/auth/instagram-contract-probe", tags=["development"])
Configuration = Annotated[Settings, Depends(get_settings)]
diagnostic_store = PrivateDiagnosticStore()


def require_development(settings: Settings) -> None:
    if settings.environment != "development":
        raise HTTPException(404, "Not found")


def get_contract_probe(settings: Configuration) -> InstagramContractProbe:
    require_development(settings)
    if (
        not settings.instagram_experimental_contract_probe_enabled
        or settings.instagram_integration_mode != "real"
    ):
        raise HTTPException(503, "Contract probe unavailable")
    assert settings.instagram_redirect_uri
    return InstagramContractProbe(
        InstagramContractProbeProvider(InstagramOAuthConfig.from_settings(settings)),
        get_oauth_state_store(),
        settings.instagram_redirect_uri,
        settings.oauth_state_ttl_seconds,
    )


Service = Annotated[InstagramContractProbe, Depends(get_contract_probe)]


def cookie_name(settings: Settings) -> str:
    return (
        "superapp_instagram_contract_binding_dev"
        if settings.session_dev_cookie_enabled
        else "__Host-superapp_instagram_contract_binding"
    )


def binding_cookie(
    response: Response, binding: str, settings: Settings, clear: bool = False
) -> None:
    response.set_cookie(
        cookie_name(settings),
        binding,
        max_age=0 if clear else settings.oauth_state_ttl_seconds,
        httponly=True,
        secure=not settings.session_dev_cookie_enabled,
        samesite="lax",
        path="/",
    )
    response.headers["Cache-Control"] = "private, no-store"


@router.get("/availability")
async def availability(settings: Configuration) -> dict[str, bool]:
    require_development(settings)
    return {"enabled": settings.instagram_experimental_contract_probe_enabled}


@router.post("/start")
async def start(request: Request, settings: Configuration, service: Service) -> Response:
    require_development(settings)
    validate_origin(request, settings)
    if request.query_params or await request.body():
        raise HTTPException(400, "This action has no request parameters")
    binding = request.cookies.get(cookie_name(settings), "")
    if not valid_secret(binding):
        binding = new_secret()
    try:
        url = await service.start(binding)
    except (OAuthProviderError, OAuthStateStoreUnavailableError) as error:
        raise oauth_failure(error) from None
    response = JSONResponse({"authorization_url": url})
    binding_cookie(response, binding, settings)
    return response


@router.post("/complete")
async def complete(request: Request, settings: Configuration, service: Service) -> Response:
    require_development(settings)
    validate_origin(request, settings)
    body = await oauth_body(request, complete=True)
    try:
        await service.complete(
            body["state"], body["code"], request.cookies.get(cookie_name(settings), "")
        )
    except (OAuthProviderError, OAuthStateError, OAuthStateStoreUnavailableError) as error:
        raise oauth_failure(error) from None
    response = JSONResponse({"status": "CONTRACT_PROBE_RECORDED"})
    binding_cookie(response, "", settings, clear=True)
    return response


# Identity diagnostics reuse this router's development-only mount and capability.
# No new production flag, auth principal, or persistence composition is introduced.
def identity_cookie_name(settings: Settings) -> str:
    return (
        "superapp_instagram_diagnostic_dev"
        if settings.session_dev_cookie_enabled
        else "__Host-superapp_instagram_diagnostic"
    )


def identity_cookie(response: Response, binding: str, settings: Settings) -> None:
    from app.dev.instagram_identity_stability import TTL_SECONDS

    response.set_cookie(
        identity_cookie_name(settings),
        binding,
        max_age=TTL_SECONDS if binding else 0,
        httponly=True,
        secure=not settings.session_dev_cookie_enabled,
        samesite="lax",
        path="/",
    )
    response.headers["Cache-Control"] = "private, no-store"


@router.get("/identity/status")
async def identity_status(request: Request, settings: Configuration, service: Service) -> Response:
    from app.dev.instagram_identity_stability import PrivateDiagnostic

    require_development(settings)
    try:
        result = diagnostic_store.get(
            request.cookies.get(identity_cookie_name(settings), "")
        ).status()
    except OAuthStateError:
        # No automatic baseline or phase selection on GET.
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        result = PrivateDiagnostic(0, AESGCM(AESGCM.generate_key(bit_length=256))).status()
    return JSONResponse(result, headers={"Cache-Control": "private, no-store"})


@router.post("/identity/advance")
async def identity_advance(request: Request, settings: Configuration, service: Service) -> Response:
    from app.dev.instagram_identity_stability import Phase

    require_development(settings)
    validate_origin(request, settings)
    try:
        body = await request.json()
        if request.query_params or not isinstance(body, dict):
            raise ValueError
        body = cast(dict[str, object], body)
        if set(body) != {"phase"} or not isinstance(body["phase"], str):
            raise ValueError
        phase = Phase(body["phase"])
    except (ValueError, TypeError, UnicodeDecodeError):
        raise HTTPException(400, "Invalid diagnostic phase") from None
    binding = request.cookies.get(identity_cookie_name(settings), "")
    if not valid_secret(binding):
        binding = new_secret()
    try:
        entry = diagnostic_store.advance(binding, phase)
    except OAuthStateError as error:
        raise oauth_failure(error) from None
    response = JSONResponse(entry.status())
    identity_cookie(response, binding, settings)
    return response


@router.post("/identity/start")
async def identity_start(request: Request, settings: Configuration, service: Service) -> Response:
    from app.dev.instagram_identity_stability import InstagramIdentityStability

    require_development(settings)
    validate_origin(request, settings)
    if request.query_params or await request.body():
        raise HTTPException(400, "This action has no request parameters")
    binding = request.cookies.get(identity_cookie_name(settings), "")
    try:
        url = await InstagramIdentityStability(service, diagnostic_store).start(binding)
    except (OAuthProviderError, OAuthStateError, OAuthStateStoreUnavailableError) as error:
        raise oauth_failure(error) from None
    return JSONResponse({"authorization_url": url}, headers={"Cache-Control": "private, no-store"})


@router.post("/identity/complete")
async def identity_complete(
    request: Request, settings: Configuration, service: Service
) -> Response:
    from app.dev.instagram_identity_stability import InstagramIdentityStability

    require_development(settings)
    validate_origin(request, settings)
    body = await oauth_body(request, complete=True)
    try:
        result = await InstagramIdentityStability(service, diagnostic_store).complete(
            body["state"], body["code"], request.cookies.get(identity_cookie_name(settings), "")
        )
    except (OAuthProviderError, OAuthStateError, OAuthStateStoreUnavailableError) as error:
        raise oauth_failure(error) from None
    return JSONResponse(result, headers={"Cache-Control": "private, no-store"})


@router.post("/identity/reset")
async def identity_reset(request: Request, settings: Configuration, service: Service) -> Response:
    require_development(settings)
    validate_origin(request, settings)
    if request.query_params or await request.body():
        raise HTTPException(400, "This action has no request parameters")
    diagnostic_store.reset(request.cookies.get(identity_cookie_name(settings), ""))
    response = JSONResponse({"reset": True})
    identity_cookie(response, "", settings)
    return response
