"""Contract-probe gate, proof and secret-minimization regression checks."""

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError

from app.api.routes.instagram_contract_probe import cookie_name, get_contract_probe, router
from app.config import Settings, get_settings
from app.dev.instagram_contract_probe import PURPOSE, InstagramContractProbe
from app.identity.security import new_secret
from app.infrastructure.oauth_local import InMemoryOAuthStateStore
from app.infrastructure.platforms.instagram.contract_probe import (
    ContractEvidence,
    InstagramContractProbeProvider,
)
from app.infrastructure.platforms.instagram.oauth import InstagramOAuthConfig
from app.social.application.connection_ports import OAuthStateStore
from app.social.application.errors import OAuthStateError

ORIGIN = "https://app.test"
REDIRECT = ORIGIN + "/connect/instagram/callback"
SCOPES = "instagram_business_basic,instagram_business_manage_insights"


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = dict(
        _env_file=None,
        web_origin=ORIGIN,
        instagram_redirect_uri=REDIRECT,
        instagram_integration_mode="real",
        instagram_app_id="test-app-id",
        instagram_app_secret="test-private-secret",
        instagram_experimental_contract_probe_enabled=True,
        instagram_authorization_url="https://www.instagram.com/oauth/authorize?"
        + urlencode(
            {
                "client_id": "test-app-id",
                "redirect_uri": REDIRECT,
                "response_type": "code",
                "scope": SCOPES,
            }
        ),
    )
    return Settings(**(values | overrides))


def service(
    states: OAuthStateStore | None = None, *, failure: bool = False
) -> tuple[InstagramContractProbe, OAuthStateStore, list[tuple[str, str]]]:
    calls: list[tuple[str, str]] = []

    def provider(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            if failure:
                return httpx.Response(
                    400, json={"error": {"message": "test-private-secret", "code": "test-code"}}
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "access_token": "test-provider-token",
                            "user_id": "test-identity",
                            "permissions": ["instagram_business_basic", "test-private-secret"],
                            "expires_in": 3600,
                        }
                    ],
                    "test-private-secret": "test-code",
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "test-identity",
                "user_id": "test-resource",
                "username": "test-name",
                "name": "test-name",
                "account_type": "BUSINESS",
                "access_token": "test-provider-token",
            },
        )

    config = InstagramOAuthConfig.from_settings(settings())
    store = states or InMemoryOAuthStateStore()
    return (
        InstagramContractProbe(
            InstagramContractProbeProvider(config, httpx.MockTransport(provider)),
            store,
            REDIRECT,
            600,
        ),
        store,
        calls,
    )


def test_default_disabled_and_no_attestation_required():
    assert not Settings().instagram_experimental_contract_probe_enabled
    configured = settings()
    assert not configured.instagram_contract_verified
    assert not configured.instagram_login_subject_verified
    assert not configured.instagram_auth_enabled
    assert not configured.instagram_auth_signup_enabled
    assert configured.token_vault_master_key is None


@pytest.mark.parametrize("environment", ["production", "staging", "test"])
def test_non_development_fails_closed(environment: str):
    with pytest.raises(ValidationError, match="development real mode"):
        settings(environment=environment)


@pytest.mark.parametrize(
    "flag",
    ["instagram_auth_enabled", "instagram_auth_signup_enabled", "instagram_identity_probe_enabled"],
)
def test_probe_cannot_enable_login_signup_or_identity_probe(flag: str):
    with pytest.raises(ValidationError):
        settings(**{flag: True})


@pytest.mark.parametrize(
    "missing",
    [
        "instagram_app_id",
        "instagram_app_secret",
        "instagram_authorization_url",
        "instagram_redirect_uri",
        "web_origin",
    ],
)
def test_provider_configuration_required(missing: str):
    with pytest.raises(ValidationError):
        settings(**{missing: None})


def test_normal_real_startup_still_requires_verification():
    with pytest.raises(ValidationError):
        settings(instagram_experimental_contract_probe_enabled=False)


def test_normal_provider_and_login_composition_remain_unavailable(monkeypatch: pytest.MonkeyPatch):
    import app.api.browser_connections as connections
    from app.api.routes.auth_instagram import get_instagram_auth

    monkeypatch.setattr(connections, "get_settings", settings)
    connections.get_browser_provider.cache_clear()
    try:
        with pytest.raises(HTTPException) as error:
            connections.get_browser_provider()
        assert error.value.status_code == 503
        with pytest.raises(HTTPException):
            get_instagram_auth(settings())
    finally:
        connections.get_browser_provider.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_sanitized_evidence_and_single_use(caplog: pytest.LogCaptureFixture, failure: bool):
    probe, _, calls = service(failure=failure)
    binding = new_secret()
    url = await probe.start(binding)
    state = parse_qs(urlsplit(url).query)["state"][0]
    caplog.set_level("INFO", logger="app.infrastructure.platforms.instagram.contract_probe")
    await probe.complete(state, "test-code", binding)
    record = json.loads(caplog.records[-1].message.split("instagram_contract_probe ")[1])
    encoded = json.dumps(record)
    for secret in (
        state,
        binding,
        "test-code",
        "test-provider-token",
        "test-private-secret",
        "test-identity",
        "test-resource",
        "test-name",
    ):
        assert secret not in encoded
    assert record["authorization"]["redirect_uri_equal"] is True
    assert record["refresh"]["outcome"] == "NOT EXECUTED"
    assert record["long_token"]["outcome"] == "NOT EXECUTED"
    assert record["short_token"]["outcome"] == ("HTTP 4xx" if failure else "HTTP 2xx")
    if not failure:
        assert record["short_token"]["data_item_fields"]["access_token"] == "string"
        assert record["profile"]["fields"]["id"] == "string"
        assert record["granted_requested_scopes"] == ["instagram_business_basic"]
    else:
        assert record["short_token"]["error_fields"] == {"code": "string", "message": "string"}
    assert calls == [("POST", "/oauth/access_token")] + ([] if failure else [("GET", "/v25.0/me")])
    with pytest.raises(OAuthStateError):
        await probe.complete(state, "test-code", binding)


@pytest.mark.asyncio
@pytest.mark.parametrize("binding_kind", ["missing", "wrong"])
async def test_browser_binding_required_and_bad_binding_consumes_state(binding_kind: str):
    probe, _, calls = service()
    binding = new_secret()
    state = parse_qs(urlsplit(await probe.start(binding)).query)["state"][0]
    with pytest.raises(OAuthStateError):
        await probe.complete(state, "test-code", "" if binding_kind == "missing" else new_secret())
    with pytest.raises(OAuthStateError):
        await probe.complete(state, "test-code", binding)
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose", ["instagram_login", "connect", "legacy"])
async def test_distinct_state_purpose_rejects_other_flows(purpose: str):
    probe, states, calls = service()
    binding = new_secret()
    state = parse_qs(urlsplit(await probe.start(binding)).query)["state"][0]
    proof = await states.consume(state, now=datetime.now(UTC))
    assert proof and proof.purpose == PURPOSE
    await states.create(replace(proof, purpose=purpose))
    with pytest.raises(OAuthStateError):
        await probe.complete(state, "test-code", binding)
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [None, "https://foreign.test", ORIGIN + "/"])
@pytest.mark.parametrize("endpoint", ["start", "complete"])
async def test_exact_origin_mandatory(origin: str | None, endpoint: str):
    app = FastAPI()
    app.include_router(router)
    probe, _, calls = service()
    app.dependency_overrides[get_contract_probe] = lambda: probe
    app.dependency_overrides[get_settings] = lambda: settings()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=ORIGIN) as browser:
        response = await browser.post(
            "/api/v1/auth/instagram-contract-probe/" + endpoint,
            headers={"Origin": origin} if origin else {},
        )
        assert response.status_code == 403
    assert not calls


@pytest.mark.asyncio
async def test_explicit_complete_cookie_policy_and_no_session_issued():
    app = FastAPI()
    app.include_router(router)
    probe, _, calls = service()
    app.dependency_overrides[get_contract_probe] = lambda: probe
    app.dependency_overrides[get_settings] = lambda: settings()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=ORIGIN) as browser:
        response = await browser.post(
            "/api/v1/auth/instagram-contract-probe/start", headers={"Origin": ORIGIN}
        )
        assert response.status_code == 200
        cookie = response.headers["set-cookie"]
        assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie
        assert cookie.startswith(cookie_name(settings()) + "=")
        authorization_url: str = response.json()["authorization_url"]
        state = parse_qs(urlsplit(authorization_url).query)["state"][0]
        response = await browser.get("/api/v1/auth/instagram-contract-probe/complete")
        assert response.status_code == 405 and not calls
        response = await browser.post(
            "/api/v1/auth/instagram-contract-probe/complete",
            headers={"Origin": ORIGIN},
            json={"state": state, "code": "test-code"},
        )
        assert response.json() == {"status": "CONTRACT_PROBE_RECORDED"}
        assert response.headers["set-cookie"].startswith(cookie_name(settings()) + "=")
        assert "superapp_session" not in response.headers["set-cookie"]


@pytest.mark.asyncio
async def test_production_routes_unavailable_even_with_service_override():
    app = FastAPI()
    app.include_router(router)
    probe, _, calls = service()
    app.dependency_overrides[get_contract_probe] = lambda: probe
    app.dependency_overrides[get_settings] = lambda: Settings.model_construct(
        environment="production"
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=ORIGIN) as browser:
        for method, endpoint in (("GET", "availability"), ("POST", "start"), ("POST", "complete")):
            response = await browser.request(
                method, "/api/v1/auth/instagram-contract-probe/" + endpoint
            )
            assert response.status_code == 404
    assert not calls


def test_operator_and_worker_composition_cannot_bypass_contract(monkeypatch: pytest.MonkeyPatch):
    import app.api.dependencies as dependencies
    import app.workflows.worker as worker

    monkeypatch.setattr(dependencies, "get_settings", settings)
    monkeypatch.setattr(worker, "get_settings", settings)
    dependencies.get_instagram_oauth_provider.cache_clear()
    try:
        with pytest.raises(HTTPException):
            dependencies.get_instagram_oauth_provider()
        for build in (
            worker.build_content_page_sync_activities,
            worker.build_content_metrics_sync_activities,
        ):
            with pytest.raises(ValueError, match="verified contract"):
                build()
    finally:
        dependencies.get_instagram_oauth_provider.cache_clear()


def test_production_application_does_not_mount_probe(monkeypatch: pytest.MonkeyPatch):
    import importlib

    import app.config as configuration
    import app.main as main

    with monkeypatch.context() as context:
        context.setattr(
            configuration,
            "get_settings",
            lambda: Settings.model_construct(environment="production"),
        )
        production = importlib.reload(main).app
        assert not any(
            "instagram-contract-probe" in getattr(route, "path", "") for route in production.routes
        )
    importlib.reload(main)


@pytest.mark.parametrize(
    "missing", ["instagram_app_id", "instagram_app_secret", "instagram_authorization_url"]
)
@pytest.mark.parametrize("value", ["", "   "])
def test_probe_requires_nonblank_private_configuration(missing: str, value: str):
    with pytest.raises(ValidationError, match="nonblank private configuration"):
        settings(**{missing: value})


def test_authorization_path_cannot_leak_configured_sensitive_data():
    from dataclasses import replace

    from app.infrastructure.platforms.instagram.oauth import InstagramOAuthAdapterError

    configured = InstagramOAuthConfig.from_settings(settings())
    with pytest.raises(InstagramOAuthAdapterError, match="invalid_authorization_configuration"):
        InstagramContractProbeProvider(
            replace(configured, authorization_url="https://www.instagram.com/private-path-value")
        )
    probe, _, _ = service()
    shape = probe.provider.authorization_shape(
        "https://www.instagram.com/private-path-value", REDIRECT, ()
    )
    assert shape.path == "UNRECOGNIZED"


@pytest.mark.asyncio
async def test_http_child_loggers_cannot_leak_probe_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def provider(request: httpx.Request) -> httpx.Response:
        for name in ("httpx", "httpcore", "httpcore.connection", "httpx.private"):
            logging.getLogger(name).debug("%s %s", request.url, request.content)
        if request.method == "POST":
            return httpx.Response(200, json={
                "access_token": "private-token-marker", "user_id": "test-identity",
                "permissions": SCOPES.split(","),
            })
        return httpx.Response(200, json={"id": "test-identity"})

    diagnostic = InstagramContractProbeProvider(
        InstagramOAuthConfig.from_settings(settings()), httpx.MockTransport(provider)
    )
    caplog.set_level(logging.DEBUG)
    for name in ("httpx", "httpcore", "httpcore.connection", "httpx.private"):
        logging.getLogger(name).disabled = False
        logging.getLogger(name).setLevel(logging.DEBUG)
    await diagnostic.probe("private-secret-marker", REDIRECT, ContractEvidence())
    assert "private-token-marker" not in caplog.text
    assert "private-secret-marker" not in caplog.text
