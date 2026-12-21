"""Application-owned, offline probe validation. Exit codes only; no private output."""

import asyncio
from collections.abc import Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit

from app.config import Settings
from app.infrastructure.platforms.instagram.contract_probe import InstagramContractProbeProvider
from app.infrastructure.platforms.instagram.oauth import (
    INSTAGRAM_REELS_INSIGHTS_SCOPES,
    InstagramOAuthConfig,
)
from app.social.application.connection_dtos import AuthorizationRequest


def runtime_authorization_url(backend: Mapping[str, str]) -> str:
    """Load private Settings normally; validate before replacing the callback in memory."""
    from app.dev.tunnel import validate_origin

    settings = Settings(
        environment="development",
        web_origin=backend["APP_WEB_ORIGIN"],
        instagram_redirect_uri=backend["APP_INSTAGRAM_REDIRECT_URI"],
        session_dev_cookie_enabled=False,
        dev_auth_bypass_enabled=True,
        instagram_integration_mode="real",
        instagram_contract_verified=False,
        instagram_experimental_contract_probe_enabled=True,
        instagram_auth_enabled=False,
        instagram_auth_signup_enabled=False,
        instagram_login_subject_verified=False,
    )
    configured = settings.instagram_authorization_url or ""
    parameters = dict(parse_qsl(urlsplit(configured).query, keep_blank_values=True))
    callback = parameters.get("redirect_uri", "")
    suffix = "/connect/instagram/callback"
    if not callback.endswith(suffix):
        raise ValueError("Invalid configured callback")
    validate_origin(callback.removesuffix(suffix))
    # Preserve all existing provider checks, including duplicates, scope, client ID,
    # endpoint and unknown parameters. Only callback equality uses the old origin.
    if asyncio.run(check(settings.model_copy(update={"instagram_redirect_uri": callback}))) != 0:
        raise ValueError("Invalid configured authorization contract")
    validate_origin(settings.web_origin or "")
    authorization_url = "https://www.instagram.com/oauth/authorize?" + urlencode(
        {
            "client_id": settings.instagram_app_id,
            "redirect_uri": settings.instagram_redirect_uri,
            "response_type": "code",
            "scope": ",".join(INSTAGRAM_REELS_INSIGHTS_SCOPES),
        }
    )
    if (
        asyncio.run(
            check(settings.model_copy(update={"instagram_authorization_url": authorization_url}))
        )
        != 0
    ):
        raise ValueError("Invalid runtime authorization contract")
    return authorization_url


async def check(settings: Settings) -> int:
    if (
        settings.environment != "development"
        or settings.instagram_integration_mode != "real"
        or not settings.instagram_experimental_contract_probe_enabled
        or settings.instagram_contract_verified
        or settings.instagram_auth_enabled
        or settings.instagram_auth_signup_enabled
        or settings.instagram_login_subject_verified
        or settings.instagram_identity_probe_enabled
    ):
        return 2
    try:
        provider = InstagramContractProbeProvider(InstagramOAuthConfig.from_settings(settings))
        await provider.build_authorization_request(
            AuthorizationRequest(
                state="launcher-offline-validation",
                redirect_uri=settings.instagram_redirect_uri or "",
                scopes=INSTAGRAM_REELS_INSIGHTS_SCOPES,
            )
        )
    except Exception:
        return 3
    return 0


def main() -> int:
    try:
        settings = Settings()
    except Exception:
        return 2
    try:
        return asyncio.run(check(settings))
    except Exception:
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
