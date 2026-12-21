"""Real-user profile never enables synthetic/developer/provider-write capabilities."""

import runpy
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app import config
from app.api import pilot
from app.config import Settings
from app.decision.decision import validate_decision
from app.decision.wire import model_context_json
from app.infrastructure.pilot_ideas import NeutralIdeaProvider
from test_decision_v1 import context


def real_settings(**changes: Any) -> Settings:
    values: dict[str, Any] = dict(
        _env_file=None,
        environment="real-user-pilot",
        real_user_pilot_enabled=True,
        real_user_pilot_ingress_enabled=True,
        real_user_pilot_rate_key="r" * 43,
        database_url="postgresql+asyncpg://test:test@127.0.0.1/test",
        web_origin="https://pilot.example.invalid",
        development_auth_enabled=False,
        llm_provider="disabled",
        instagram_integration_mode="real",
        instagram_contract_verified=True,
        instagram_app_id="10001",
        instagram_app_secret="synthetic-not-a-provider-secret",
        instagram_redirect_uri="https://pilot.example.invalid/connect/instagram/callback",
        instagram_authorization_url="https://www.instagram.com/oauth/authorize",
        token_vault_master_key="c3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3M=",
    )
    values.update(changes)
    return Settings(**values)


@pytest.mark.parametrize(
    "changes",
    [
        {"temporary_pilot_enabled": True},
        {"temporary_pilot_synthetic_only": True},
        {"temporary_pilot_rate_key": "x" * 43},
        {"real_user_pilot_rate_key": None},
        {"environment": "development"},
        {"development_auth_enabled": True},
        {"dev_auth_bypass_enabled": True},
        {"session_dev_cookie_enabled": True},
        {"instagram_integration_mode": "mock"},
        {"instagram_auth_enabled": True},
        {"instagram_auth_signup_enabled": True},
        {"instagram_contract_verified": False},
        {"instagram_identity_probe_enabled": True},
        {"instagram_refresh_enabled": True},
        {"recommendation_fixture_enabled": True},
        {"llm_provider": "ollama"},
        {"token_vault_master_key": None},
        {"token_vault_master_key": "broken"},
        {"content_import_max_items": 50},
        {"content_import_max_pages": 10},
        {"web_origin": "https://*.trycloudflare.com"},
        {"instagram_redirect_uri": "https://other.invalid/connect/instagram/callback"},
    ],
)
def test_real_profile_rejects_unsafe_combinations(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        real_settings(**changes)


def test_real_surface_keeps_synthetic_surface_unchanged() -> None:
    uuid = "00000000-0000-0000-0000-000000000001"
    for method, path in [
        ("POST", "/api/v1/social-connections/instagram/start"),
        ("POST", "/api/v1/social-connections/instagram/complete"),
        ("GET", "/api/v1/workspace/insights"),
        ("POST", "/api/v1/workspace/ideas/prepare"),
        ("POST", f"/api/v1/social-accounts/instagram/{uuid}/import"),
        ("POST", f"/api/v1/social-connections/instagram/{uuid}/disconnect"),
    ]:
        assert pilot.real_pilot_route(method, path)
        assert not pilot.pilot_route(method, path)
    for path in [
        "/docs",
        "/openapi.json",
        "/api/v1/auth/dev-login",
        "/api/v1/auth/email/start",
        "/api/v1/auth/instagram/start",
        "/api/v1/recommendations/generate",
        "/api/v1/social-connections/instagram/mock/consent",
    ]:
        for method in ("GET", "POST", "DELETE", "PUT"):
            assert not pilot.real_pilot_route(method, path)


def test_real_profile_mounts_account_center(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = real_settings()
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    application = runpy.run_path(str(Path(__file__).parents[1] / "src/app/main.py"))["app"]
    paths = application.openapi()["paths"]
    assert "get" in paths["/api/v1/workspace/accounts"]
    assert "get" in paths["/api/v1/workspace/accounts/{account_id}/avatar"]
    assert "post" in paths["/api/v1/workspace/accounts/{account_id}/select"]
    assert "/api/v1/auth/dev-login" not in paths


def test_non_provider_roles_do_not_need_or_accept_provider_secrets() -> None:
    values = dict(
        real_user_pilot_role="operator",
        instagram_integration_mode="disabled",
        instagram_contract_verified=False,
        instagram_app_secret=None,
        instagram_app_id=None,
        token_vault_master_key=None,
        instagram_redirect_uri=None,
        instagram_authorization_url=None,
        real_user_pilot_rate_key=None,
    )
    assert real_settings(**values).real_user_pilot_enabled
    with pytest.raises(ValidationError):
        real_settings(**{**values, "instagram_app_secret": "unexpected"})


@pytest.mark.asyncio
async def test_deny_all_bootstrap_and_host_enforcement(monkeypatch: pytest.MonkeyPatch) -> None:
    async def endpoint(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/api/v1/workspace/status", endpoint)])
    app.add_middleware(pilot.PilotBoundaryMiddleware)
    settings = real_settings(real_user_pilot_ingress_enabled=False)
    monkeypatch.setattr(pilot, "get_settings", lambda: settings)
    transport = ASGITransport(app=app, client=("127.0.0.1", 1))
    async with AsyncClient(transport=transport, base_url="https://pilot.example.invalid") as client:
        assert (await client.get("/api/v1/workspace/status")).status_code == 503
        policy = await client.get(pilot.POLICY_PATH, headers={"Host": "localhost"})
        assert policy.json()["real_user"] is True and policy.json()["accepting"] is False
        settings.real_user_pilot_ingress_enabled = True
        assert (
            await client.get("/api/v1/workspace/status", headers={"Host": "evil.invalid"})
        ).status_code == 404
        assert (
            await client.get(
                "/api/v1/workspace/status", headers={"X-Forwarded-Host": "pilot.example.invalid"}
            )
        ).status_code == 404
        assert (
            await client.post(
                "/api/v1/social-connections/instagram/start",
                headers={"Origin": "https://evil.invalid"},
            )
        ).status_code == 403


@pytest.mark.asyncio
async def test_neutral_idea_uses_unchanged_grounding_and_no_observations() -> None:
    from app.decision.decision import DecisionOutputV1

    ctx = context()
    raw = await NeutralIdeaProvider().generate(model_context_json(ctx))
    output = DecisionOutputV1.model_validate_json(raw)
    validate_decision(ctx, output)
    assert output.status == "generic_ideation"
    assert not output.observations and not output.interpretations
    assert output.generic_idea and output.generic_idea.non_personalized
