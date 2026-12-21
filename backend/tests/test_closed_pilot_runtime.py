"""Full product routing uses Instagram sessions; legacy pilot bypasses stay closed."""

from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.config import Settings


def profile(**changes: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "environment": "closed-pilot",
        "database_url": "postgresql+asyncpg://runtime@127.0.0.1/runtime",
        "web_origin": "https://localhost:18574",
        "development_auth_enabled": False,
        "legal_onboarding_enabled": True,
        "llm_provider": "disabled",
        "creator_studio_enabled": True,
        "creator_studio_owner_id": uuid4(),
    }
    return Settings(**(values | changes))


def test_local_profile_keeps_full_router_and_secure_cookies() -> None:
    settings = profile()
    assert not settings.restricted_pilot_enabled
    assert not settings.session_dev_cookie_enabled
    assert not settings.instagram_auth_enabled
    assert settings.legal_onboarding_enabled and settings.creator_studio_enabled


def test_external_studio_requires_explicit_tunnel_profile() -> None:
    with pytest.raises(ValidationError):
        profile(web_origin="https://closed-test.trycloudflare.com")
    assert profile(
        web_origin="https://closed-test.trycloudflare.com", creator_studio_tunnel_enabled=True
    ).creator_studio_tunnel_enabled


def test_multi_user_studio_is_explicit_and_requires_legal_closed_profile() -> None:
    assert not profile().creator_studio_multi_user_enabled
    assert profile(creator_studio_multi_user_enabled=True).creator_studio_multi_user_enabled
    for changes in (
        {"environment": "development"},
        {"legal_onboarding_enabled": False},
        {"read_only_enabled": True},
        {"temporary_pilot_enabled": True},
    ):
        with pytest.raises(ValidationError):
            profile(creator_studio_multi_user_enabled=True, **changes)


def test_internal_team_test_does_not_claim_legal_acceptance() -> None:
    settings = profile(
        closed_team_test_enabled=True,
        legal_onboarding_enabled=False,
        creator_studio_multi_user_enabled=True,
    )
    assert settings.closed_team_test_enabled
    assert not settings.legal_onboarding_enabled
    assert not settings.session_dev_cookie_enabled
    for changes in (
        {"environment": "development"},
        {"legal_onboarding_enabled": True},
        {"creator_studio_multi_user_enabled": False},
        {"development_auth_enabled": True},
        {"session_dev_cookie_enabled": True},
    ):
        with pytest.raises(ValidationError):
            profile(
                **(
                    {
                        "closed_team_test_enabled": True,
                        "legal_onboarding_enabled": False,
                        "creator_studio_multi_user_enabled": True,
                    }
                    | changes
                )
            )


@pytest.mark.parametrize(
    "change",
    [
        {"development_auth_enabled": True},
        {"dev_auth_bypass_enabled": True},
        {"session_dev_cookie_enabled": True},
        {"legal_onboarding_enabled": False},
        {"temporary_pilot_enabled": True},
        {"real_user_pilot_enabled": True},
        {"real_user_pilot_ingress_enabled": True},
        {"pilot_email_allowlist": ["someone@example.invalid"]},
        {"mail_adapter": "ses"},
        {"instagram_integration_mode": "mock"},
        {"instagram_refresh_enabled": True},
        {"instagram_identity_probe_enabled": True},
        {"instagram_experimental_contract_probe_enabled": True},
        {"instagram_hashtag_live_probe_enabled": True},
        {"youtube_trends_enabled": True},
        {"creator_processing_enabled": True},
        {"llm_provider": "ollama"},
        {"recommendation_fixture_enabled": True},
        {"creator_studio_owner_id": None},
        {"web_origin": "http://localhost:18574"},
    ],
)
def test_closed_profile_rejects_unsafe_execution_and_auth(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        profile(**change)
