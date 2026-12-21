"""Composition for session-authenticated social connection use cases."""

from datetime import timedelta
from functools import lru_cache
from typing import Annotated

from fastapi import Depends, HTTPException

from app.api.dependencies import get_oauth_state_store, get_runtime_token_vault
from app.config import get_settings
from app.infrastructure.persistence.browser_connections import (
    SqlAlchemyBrowserConnectionPersistence,
)
from app.infrastructure.platforms.instagram.identity_probe import record_identity_evidence
from app.infrastructure.platforms.instagram.mock_connection import MockInstagramConnectionProvider
from app.infrastructure.platforms.instagram.oauth import (
    INSTAGRAM_REELS_INSIGHTS_SCOPES,
    InstagramOAuthConfig,
    InstagramOAuthProvider,
)
from app.social.application.browser_connections import BrowserSocialConnections
from app.social.application.connections import StartSocialConnection


@lru_cache
def get_browser_provider() -> InstagramOAuthProvider | MockInstagramConnectionProvider:
    settings = get_settings()
    if settings.instagram_integration_mode == "mock":
        assert settings.web_origin and settings.instagram_mock_account_id
        return MockInstagramConnectionProvider(
            settings.web_origin, settings.instagram_mock_account_id
        )
    if settings.instagram_integration_mode == "real" and settings.instagram_contract_verified:
        return InstagramOAuthProvider(
            InstagramOAuthConfig.from_settings(settings),
            evidence_sink=record_identity_evidence
            if settings.instagram_identity_probe_enabled
            else None,
        )
    raise HTTPException(503, "Instagram connection is unavailable")


def get_browser_persistence() -> SqlAlchemyBrowserConnectionPersistence:
    return SqlAlchemyBrowserConnectionPersistence(
        get_runtime_token_vault() if get_settings().token_vault_master_key is not None else None,
        basic_scope=INSTAGRAM_REELS_INSIGHTS_SCOPES[0],
        insights_scope=INSTAGRAM_REELS_INSIGHTS_SCOPES[1],
    )


def get_browser_connections(
    provider: Annotated[
        InstagramOAuthProvider | MockInstagramConnectionProvider, Depends(get_browser_provider)
    ],
) -> BrowserSocialConnections:
    settings = get_settings()
    if settings.instagram_redirect_uri is None:
        raise HTTPException(503, "Instagram connection is unavailable")
    states = get_oauth_state_store()
    return BrowserSocialConnections(
        StartSocialConnection(
            provider, states, state_ttl=timedelta(seconds=settings.oauth_state_ttl_seconds)
        ),
        provider,
        provider,
        states,
        get_browser_persistence(),
        redirect_uri=settings.instagram_redirect_uri,
        basic_scope=INSTAGRAM_REELS_INSIGHTS_SCOPES[0],
        insights_scope=INSTAGRAM_REELS_INSIGHTS_SCOPES[1],
    )
