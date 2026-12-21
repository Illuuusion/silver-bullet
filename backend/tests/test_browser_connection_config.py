"""Real integrations fail closed; callbacks cannot depend on browser Host/redirect input."""

import pytest
from pydantic import ValidationError

from app.config import Settings


def configured(**changes: object) -> Settings:
    values = {
        "instagram_integration_mode": "mock",
        "instagram_mock_account_id": "explicit-test-account",
        "web_origin": "http://localhost:3000",
        "instagram_redirect_uri": "http://localhost:3000/connect/instagram/callback",
        "token_vault_master_key": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
    } | changes
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue, reportArgumentType]


def test_disabled_by_default_and_mock_requires_explicit_test_identity() -> None:
    assert Settings(_env_file=None).instagram_integration_mode == "disabled"  # pyright: ignore[reportCallIssue]
    assert configured().instagram_integration_mode == "mock"
    with pytest.raises(ValidationError):
        configured(instagram_mock_account_id=None)
    with pytest.raises(ValidationError):
        configured(environment="staging")


@pytest.mark.parametrize(
    "redirect",
    [
        "https://evil.test/connect/instagram/callback",
        "http://localhost:3000/connect/instagram/callback/",
        "http://localhost:3000/connect/instagram/callback?next=evil",
        "http://localhost:3000/api/callback",
    ],
)
def test_redirect_is_exact_server_owned_origin_and_path(redirect: str) -> None:
    with pytest.raises(ValidationError, match="exactly match"):
        configured(instagram_redirect_uri=redirect)


def test_nonlocal_http_is_forbidden_even_in_development() -> None:
    with pytest.raises(ValidationError, match="HTTPS"):
        configured(
            web_origin="http://public.example",
            instagram_redirect_uri="http://public.example/connect/instagram/callback",
        )


def test_real_mode_requires_current_contract_attestation_and_complete_config() -> None:
    with pytest.raises(ValidationError, match="attested purpose and configuration"):
        configured(instagram_integration_mode="real")
    with pytest.raises(ValidationError, match="attested purpose and configuration"):
        configured(instagram_integration_mode="real", instagram_contract_verified=True)
    with pytest.raises(ValidationError, match="encrypted vault"):
        configured(token_vault_master_key=None)
