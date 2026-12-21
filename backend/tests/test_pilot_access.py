"""Fail-closed capability and request surface; no live services."""

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.api import pilot
from app.config import Settings


def pilot_settings(**changes: Any) -> Settings:
    values: dict[str, Any] = dict(
        _env_file=None,
        environment="pilot",
        temporary_pilot_enabled=True,
        temporary_pilot_synthetic_only=True,
        temporary_pilot_rate_key=SecretStr("s" * 43),
        database_url="postgresql+asyncpg://synthetic:synthetic@127.0.0.1:55467/pilot",
        development_auth_enabled=False,
        llm_provider="disabled",
        web_origin="https://pilot.example.invalid",
    )
    values.update(changes)
    return Settings(**values)


def test_pilot_disabled_by_default() -> None:
    assert not Settings().temporary_pilot_enabled


@pytest.mark.parametrize(
    "changes",
    [
        {"environment": "production"},
        {"temporary_pilot_enabled": False},
        {"temporary_pilot_synthetic_only": False},
        {"temporary_pilot_rate_key": None},
        {"temporary_pilot_rate_key": "short"},
        {"web_origin": None},
        {"web_origin": "http://pilot.example.invalid"},
        {"web_origin": "https://*.trycloudflare.com"},
        {"web_origin": "https://pilot.example.invalid/path"},
        {"development_auth_enabled": True},
        {"dev_auth_bypass_enabled": True},
        {"session_dev_cookie_enabled": True},
        {"instagram_refresh_enabled": True},
        {"instagram_integration_mode": "real"},
        {"instagram_app_secret": "fake"},
        {"instagram_app_id": "fake"},
        {"llm_provider": "ollama"},
        {"recommendation_fixture_enabled": True},
        {"pilot_email_allowlist": ["fake@example.invalid"]},
        {"token_vault_master_key": "fake"},
        {"creator_auth_key": "fake"},
    ],
)
def test_contradictory_configuration_fails(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        pilot_settings(**changes)


def test_missing_explicit_database_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_DATABASE_URL", raising=False)
    with pytest.raises(ValidationError):
        Settings(
            environment="pilot",
            temporary_pilot_enabled=True,
            temporary_pilot_synthetic_only=True,
            temporary_pilot_rate_key=SecretStr("s" * 43),
            web_origin="https://pilot.example.invalid",
            development_auth_enabled=False,
            llm_provider="disabled",
        )


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/auth/dev-login",
        "/api/v1/auth/email/start",
        "/api/v1/auth/instagram/start",
        "/api/v1/social-connections/instagram/start",
        "/api/v1/creator-accounts",
        "/api/v1/decisions/current",
        "/api/v1/recommendations/goals",
        "/openapi.json",
        "/docs",
        "/redoc",
        "/.env",
        "/api/v1/workspace/status/",
        "/api/v1/workspace/decisions/00000000-0000-0000-0000-000000000001/accept",
        "/api/v1/workspace/drafts/00000000-0000-0000-0000-000000000001/link-publication",
    ],
)
@pytest.mark.parametrize("method", ["GET", "POST", "DELETE", "OPTIONS"])
def test_default_deny_routes(method: str, path: str) -> None:
    assert not pilot.pilot_route(method, path)


@pytest.mark.asyncio
async def test_host_origin_body_and_untrusted_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = pilot_settings()
    monkeypatch.setattr(pilot, "get_settings", lambda: settings)

    async def endpoint(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    application = Starlette(
        routes=[
            Route(
                "/api/v1/auth/pilot/login",
                endpoint,
                methods=["POST"],
            )
        ]
    )
    application.add_middleware(pilot.PilotBoundaryMiddleware)
    async with AsyncClient(
        transport=ASGITransport(app=application, client=("127.0.0.1", 1234)),
        base_url="https://pilot.example.invalid",
    ) as client:
        path = "/api/v1/auth/pilot/login"
        for headers in (
            {"Host": "evil.invalid"},
            {"Host": "pilot.example.invalid:443"},
            {"X-Forwarded-Host": "pilot.example.invalid"},
            {"Forwarded": "host=evil.invalid"},
            {"X-Forwarded-For": "1.2.3.4"},
        ):
            assert (await client.post(path, headers=headers)).status_code == 404
        for origin in (None, "https://evil.invalid", "null", "http://pilot.example.invalid"):
            assert (
                await client.post(path, headers={"Origin": origin} if origin else {})
            ).status_code == 403
        oversized = await client.post(
            path, headers={"Origin": settings.web_origin or ""}, content=b"x" * 4097
        )
        assert oversized.status_code == 413
        assert oversized.headers["cache-control"] == "private, no-store"
        assert (await client.get("/docs")).status_code == 404
        policy = await client.get(pilot.POLICY_PATH, headers={"Host": "127.0.0.1:8000"})
        assert policy.json() == {"enabled": True, "origin": settings.web_origin}
        assert (await client.get(pilot.POLICY_PATH)).status_code == 404
    async with AsyncClient(
        transport=ASGITransport(app=application, client=("192.0.2.1", 1234)),
        base_url="https://pilot.example.invalid",
    ) as remote:
        assert (await remote.get("/health")).status_code == 404
