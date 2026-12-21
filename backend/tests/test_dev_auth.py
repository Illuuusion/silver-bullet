"""Fail-closed development configuration and hidden routing."""

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.main import app


def test_development_bypass_defaults_off() -> None:
    assert not Settings(_env_file=None).dev_auth_bypass_enabled  # pyright: ignore[reportCallIssue]


@pytest.mark.parametrize("environment", ["production", "staging", "Development"])
def test_bypass_fails_closed_outside_development(environment: str) -> None:
    with pytest.raises(ValidationError, match="Development auth bypass requires development"):
        Settings(
            _env_file=None,  # pyright: ignore[reportCallIssue]
            environment=environment,
            dev_auth_bypass_enabled=True,
        )


def test_bypass_requires_configured_origin() -> None:
    with pytest.raises(ValidationError, match="explicit web_origin"):
        Settings(_env_file=None, dev_auth_bypass_enabled=True)  # pyright: ignore[reportCallIssue]


@pytest.mark.asyncio
@pytest.mark.parametrize("environment", ["development", "production"])
async def test_disabled_route_is_hidden_and_unavailable(environment: str) -> None:
    settings = Settings(_env_file=None).model_copy(  # pyright: ignore[reportCallIssue]
        update={"environment": environment}
    )
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
            for method in (client.get, client.post):
                assert (await method("/api/v1/auth/dev-login")).status_code == 404
        assert "/api/v1/auth/dev-login" not in app.openapi()["paths"]
    finally:
        app.dependency_overrides.clear()
