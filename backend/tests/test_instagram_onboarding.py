"""Attested login is independent of unverified durable credential operations."""

import pytest
from fastapi import HTTPException

from app.api.routes.auth_instagram import get_instagram_auth
from app.infrastructure.platforms.instagram.oauth import (
    InstagramLoginProvider,
    InstagramOAuthConfig,
)
from test_instagram_auth import settings, verified_real_settings
from test_instagram_oauth_adapter import FakeInstagramHttpClient


def test_login_without_connection_attestation_and_probe_does_not_enable_auth() -> None:
    values = verified_real_settings()
    values["instagram_contract_verified"] = False
    assert settings(**values).instagram_auth_enabled
    with pytest.raises(HTTPException) as error:
        get_instagram_auth(settings())
    assert error.value.detail == "login_disabled"


@pytest.mark.asyncio
@pytest.mark.parametrize("token_id", [123, "123"])
async def test_short_exchange_uses_profile_subject_and_never_upgrades(token_id: object) -> None:
    client = FakeInstagramHttpClient(
        [
            {
                "access_token": "test-only",
                "user_id": token_id,
                "permissions": ["instagram_business_basic", "instagram_business_manage_insights"],
            },
            {"id": "123", "user_id": "456", "username": "mutable"},
        ]
    )
    login = InstagramLoginProvider(
        InstagramOAuthConfig(
            app_id="test-app-id",
            app_secret="test-only",
            graph_api_version="v25.0",
            authorization_url="https://www.instagram.com/business/login",
            token_url="https://api.instagram.com/oauth/access_token",
            graph_base_url="https://graph.instagram.com",
        ),
        client,
    )
    result = await login.exchange_code("test-proof", "https://app.test/callback")
    assert result.identity.subject_id == "123"
    assert result.provider_account_id == "456"
    assert result.tokens.access_token_expires_at is None
    assert len(client.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "profile",
    [
        {"user_id": "456"},
        {"id": True, "user_id": "456"},
        {"id": " ", "user_id": "456"},
        {"id": "123.0", "user_id": "456"},
        {"id": "１２３", "user_id": "456"},
        {"id": "124", "user_id": "456"},
    ],
)
async def test_missing_or_malformed_identity_fails_closed(profile: dict[str, object]) -> None:
    from app.social.application.errors import OAuthProviderError

    client = FakeInstagramHttpClient(
        [
            {"access_token": "test-only", "user_id": 123},
            profile,
        ]
    )
    with pytest.raises(OAuthProviderError):
        await InstagramLoginProvider(
            InstagramOAuthConfig(
                app_id="test-app-id",
                app_secret="test-only",
                graph_api_version="v25.0",
                authorization_url="https://www.instagram.com/business/login",
                token_url="https://api.instagram.com/oauth/access_token",
                graph_base_url="https://graph.instagram.com",
            ),
            client,
        ).exchange_code("test-proof", "https://app.test/callback")


def test_typed_provider_errors_never_include_provider_details() -> None:
    from app.api.routes.auth_instagram import instagram_auth_failure
    from app.social.application.errors import (
        OAuthProviderError,
        OAuthStateError,
        PersistenceConflictError,
    )

    assert (
        instagram_auth_failure(OAuthProviderError("missing_profile_permission")).detail
        == "permissions_missing"
    )
    assert (
        instagram_auth_failure(OAuthProviderError("identity_mismatch")).detail == "invalid_identity"
    )
    assert (
        instagram_auth_failure(OAuthProviderError("malformed_response")).detail
        == "invalid_identity"
    )
    assert instagram_auth_failure(OAuthStateError("private-test-data")).detail == "invalid_state"
    assert (
        instagram_auth_failure(PersistenceConflictError("private-test-data")).detail
        == "ownership_conflict"
    )


@pytest.mark.parametrize("mode", ["development", "production"])
def test_auth_identity_gate_is_independent_in_both_environments(mode: str) -> None:
    from pydantic import ValidationError

    from test_creator_auth import production_settings

    values = production_settings().model_dump() if mode == "production" else {}
    values.update(verified_real_settings())
    values.update(environment=mode, instagram_contract_verified=False)
    configured = settings(**values)
    assert configured.instagram_auth_enabled and not configured.instagram_contract_verified
    with pytest.raises(ValidationError):
        settings(**(values | {"session_dev_cookie_enabled": True, "environment": "production"}))


@pytest.mark.asyncio
async def test_probe_availability_does_not_enable_normal_auth() -> None:
    from app.api.routes.auth_instagram import availability

    values = verified_real_settings()
    values.update(
        instagram_auth_enabled=False,
        instagram_auth_signup_enabled=False,
        instagram_experimental_contract_probe_enabled=True,
        instagram_contract_verified=False,
    )
    configured = settings(**values)
    assert not (await availability(configured))["enabled"]
    with pytest.raises(HTTPException):
        get_instagram_auth(configured)
