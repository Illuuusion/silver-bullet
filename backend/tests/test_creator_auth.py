"""Production configuration and credential isolation without persistent auth tables."""

from uuid import uuid4

import pytest
from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr, ValidationError

from app.api.creator_auth import CreatorCredential, issue_creator_token
from app.config import Settings
from app.main import app


def production_settings() -> Settings:
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        environment="production",
        development_auth_enabled=False,
        creator_auth_key=SecretStr(Fernet.generate_key().decode()),
        web_origin="https://creator.example",
        database_url="postgresql+asyncpg://localhost/test",
        pilot_email_allowlist=["pilot@example.com"],
        token_vault_master_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        mail_adapter="ses",
        email_sender_address="signin@example.com",
        ses_region="us-east-1",
    )


def test_credential_is_authenticated_expiring_and_key_revocable() -> None:
    settings = production_settings()
    creator = uuid4()
    assert settings.creator_auth_key is not None
    cipher = Fernet(settings.creator_auth_key.get_secret_value().encode())
    token = issue_creator_token(creator, settings)
    assert (
        CreatorCredential.model_validate_json(cipher.decrypt(token, ttl=3600)).creator_id == creator
    )
    with pytest.raises(InvalidToken):
        Fernet(Fernet.generate_key()).decrypt(token, ttl=3600)
    with pytest.raises(InvalidToken):
        cipher.decrypt(token[:-10] + "AAAAAAAAAA", ttl=3600)
    with pytest.raises(InvalidToken):
        cipher.decrypt_at_time(token, ttl=3600, current_time=cipher.extract_timestamp(token) + 3601)
    with pytest.raises(ValidationError):
        CreatorCredential.model_validate({"audience": "other-service", "creator_id": creator})


def test_production_configuration_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in ("APP_CREATOR_AUTH_KEY", "APP_WEB_ORIGIN", "APP_DATABASE_URL"):
        monkeypatch.delenv(variable, raising=False)
    with pytest.raises(ValidationError, match="production requires creator auth"):
        Settings(_env_file=None, environment="production")  # pyright: ignore[reportCallIssue]
    valid = production_settings()
    values = valid.model_dump()
    for changes in (
        {"development_auth_enabled": True},
        {"creator_auth_key": None},
        {"web_origin": "http://creator.example"},
        {"web_origin": "https://creator.example/"},
        {"web_origin": "https://*"},
        {"web_origin": "https://user:password@creator.example"},
        {"creator_auth_key": SecretStr("invalid-secret")},
    ):
        with pytest.raises(ValidationError) as failure:
            Settings(_env_file=None, **(values | changes))  # pyright: ignore[reportCallIssue]
        assert "invalid-secret" not in str(failure.value)


def test_product_openapi_has_bearer_security_and_closed_link_body() -> None:
    schema = app.openapi()
    root = "/api/v1/decisions/{decision_id}/trials/{trial_number}"
    assert schema["paths"][f"{root}/link-content"]["post"]["security"] == [{"HTTPBearer": []}]
    assert schema["paths"][f"{root}/candidate-content"]["get"]["security"] == [{"HTTPBearer": []}]
    assert schema["paths"]["/api/v1/creator-accounts"]["get"]["security"] == [{"HTTPBearer": []}]
    link = schema["components"]["schemas"]["LinkContentRequest"]
    assert link["additionalProperties"] is False
    assert set(link["properties"]) == {"content_item_id"}


@pytest.mark.asyncio
async def test_development_header_dependency_is_disabled_in_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from app.api.dependencies import get_development_creator_id

    monkeypatch.setattr("app.api.dependencies.get_settings", production_settings)
    with pytest.raises(HTTPException) as failure:
        await get_development_creator_id(str(uuid4()))
    assert failure.value.status_code == 501
