"""Release capability denials never touch authentication DB or providers."""

from base64 import urlsafe_b64encode
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from app.api.routes.recommendations import get_repository
from app.config import Settings, get_settings
from app.infrastructure.database import get_session
from app.main import app


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("environment", "enabled"),
    [("development", False), ("production", False), ("production", True), ("test", True)],
)
async def test_disabled_routes_fail_before_database_or_provider(
    environment: str, enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        environment=environment,
        recommendation_fixture_enabled=enabled,
        development_auth_enabled=False,
        creator_auth_key=SecretStr(urlsafe_b64encode(b"r" * 32).decode()),
        token_vault_master_key=SecretStr(urlsafe_b64encode(b"v" * 32).decode()),
        database_url="postgresql+asyncpg://fixture:fixture@127.0.0.1:1/unused",
        web_origin="https://example.invalid",
        mail_adapter="ses",
        email_sender_address="fixture@example.invalid",
        ses_region="eu-west-1",
        pilot_email_allowlist=["fixture@example.invalid"],
    )

    def forbidden_dependency() -> None:
        pytest.fail("disabled recommendation reached database/repository/provider")

    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    monkeypatch.setitem(app.dependency_overrides, get_session, forbidden_dependency)
    monkeypatch.setitem(app.dependency_overrides, get_repository, forbidden_dependency)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for path in ("goals", "history", str(uuid4())):
            response = await client.get(f"/api/v1/recommendations/{path}?provider=ollama")
            assert response.status_code == 404
        for path in ("goals", "generate"):
            response = await client.post(
                f"/api/v1/recommendations/{path}",
                json={"provider": "ollama", "model": "unapproved"},
                headers={"X-Provider": "ollama", "Authorization": "Bearer unapproved"},
            )
            assert response.status_code == 404


def test_fixture_capability_is_default_off() -> None:
    assert Settings.model_fields["recommendation_fixture_enabled"].default is False
