"""Login proof, independent gates and allowlisted diagnostic evidence."""

from dataclasses import asdict, replace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.identity.instagram import InstagramAuthentication, InstagramSignupNotEnabled
from app.identity.security import new_secret
from app.infrastructure.oauth_local import InMemoryOAuthStateStore
from app.infrastructure.platforms.instagram.identity_probe import InstagramIdentityEvidence
from app.social.application.errors import OAuthStateError
from test_instagram_oauth_adapter import FakeInstagramHttpClient, provider


def settings(**values: Any) -> Settings:
    values["_env_file"] = None
    return Settings(**values)


@pytest.mark.parametrize("flag", ["instagram_auth_enabled", "instagram_auth_signup_enabled"])
@pytest.mark.parametrize("mode", ["disabled", "mock", "real"])
def test_auth_gates_fail_closed(flag: str, mode: str) -> None:
    with pytest.raises(ValidationError):
        settings(**{flag: True, "instagram_integration_mode": mode})


@pytest.mark.parametrize("missing", ["instagram_login_subject_verified"])
def test_independent_attestations_required(missing: str) -> None:
    values = verified_real_settings()
    values[missing] = False
    with pytest.raises(ValidationError, match="verified real login subject"):
        settings(**values)


def test_probe_cannot_run_in_production_or_mock() -> None:
    for values in ({"environment": "production"}, {"instagram_integration_mode": "mock"}):
        with pytest.raises(ValidationError):
            settings(instagram_identity_probe_enabled=True, **values)


def client() -> FakeInstagramHttpClient:
    profile: dict[str, object] = {"id": "principal", "user_id": "resource", "username": "renamed"}
    return FakeInstagramHttpClient(
        [
            {
                "access_token": "test-short",
                "user_id": "token-principal",
                "permissions": ["instagram_business_basic"],
            },
            profile,
            {"access_token": "test-long", "token_type": "bearer", "expires_in": 5_184_000},
            profile,
            profile,
        ]
    )


def service(*, login: bool = False):
    adapter = provider(client())
    persistence = AsyncMock()
    states = InMemoryOAuthStateStore()
    return (
        InstagramAuthentication(
            adapter,
            adapter,
            states,
            persistence,
            issuer="test-app-id",
            redirect_uri="https://app.test/callback",
            scopes=("instagram_business_basic", "instagram_business_manage_insights"),
            ttl_seconds=600,
            login_enabled=login,
            signup_enabled=False,
        ),
        persistence,
        states,
    )


@pytest.mark.asyncio
async def test_probe_never_calls_persistence_and_replay_is_rejected() -> None:
    auth, persistence, _ = service()
    binding = new_secret()
    start = await auth.start(binding)
    with pytest.raises(InstagramSignupNotEnabled):
        await auth.complete(start.state, "test-proof", binding, "")
    persistence.complete.assert_not_called()
    with pytest.raises(OAuthStateError):
        await auth.complete(start.state, "test-proof", binding, "")


@pytest.mark.asyncio
async def test_wrong_binding_consumes_state_before_provider_http() -> None:
    auth, persistence, _ = service()
    binding = new_secret()
    start = await auth.start(binding)
    with pytest.raises(OAuthStateError):
        await auth.complete(start.state, "test-proof", new_secret(), "")
    with pytest.raises(OAuthStateError):
        await auth.complete(start.state, "test-proof", binding, "")
    persistence.complete.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("purpose", "connect"),
        ("provider", "foreign"),
        ("redirect_uri", "https://foreign.test"),
    ],
)
async def test_state_namespace_isolation(field: str, value: str) -> None:
    auth, _, states = service()
    binding = new_secret()
    start = await auth.start(binding)
    from datetime import UTC, datetime

    state = await states.consume(start.state, now=datetime.now(UTC))
    assert state is not None
    await states.create(replace(state, **{field: value}))
    with pytest.raises(OAuthStateError):
        await auth.complete(start.state, "test-proof", binding, "")


@pytest.mark.asyncio
async def test_verified_flow_uses_profile_principal_not_resource_or_token_id() -> None:
    auth, persistence, _ = service(login=True)
    binding = new_secret()
    start = await auth.start(binding)
    assert parse_qs(urlsplit(start.authorization_url).query)["state"] == [start.state]
    await auth.complete(start.state, "test-proof", binding, "")
    result, account = persistence.complete.call_args.args
    assert result.identity.subject_id == "principal"
    assert result.identity.issuer == "test-app-id"
    assert account.provider_account_id == "resource"
    assert persistence.complete.call_args.kwargs["signup_enabled"] is False


def test_evidence_allowlist_contains_no_oauth_secrets() -> None:
    evidence = InstagramIdentityEvidence(
        issuer="app",
        token_response_user_id_present=True,
        profile_id="principal",
        profile_user_id="resource",
        account_type="BUSINESS",
        username="renamed",
    )
    assert set(asdict(evidence)) == {
        "issuer",
        "token_response_user_id_present",
        "profile_id",
        "profile_user_id",
        "account_type",
        "username",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [None, "https://app.test.evil", "https://app.test/"])
async def test_anonymous_start_requires_exact_origin(origin: str | None) -> None:
    from httpx import ASGITransport, AsyncClient

    from app.api.routes.auth_instagram import get_instagram_auth
    from app.config import get_settings
    from app.main import app

    auth, _, _ = service()
    app.dependency_overrides[get_instagram_auth] = lambda: auth
    app.dependency_overrides[get_settings] = lambda: settings(web_origin="https://app.test")
    try:
        async with AsyncClient(
            transport=ASGITransport(app), base_url="https://app.test"
        ) as browser:
            response = await browser.post(
                "/api/v1/auth/instagram/start", headers={"Origin": origin} if origin else {}
            )
            assert response.status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_browser_cookie_and_probe_response_never_disclose_metadata() -> None:
    from httpx import ASGITransport, AsyncClient

    from app.api.routes.auth_instagram import get_instagram_auth
    from app.config import get_settings
    from app.main import app

    auth, persistence, _ = service()
    app.dependency_overrides[get_instagram_auth] = lambda: auth
    app.dependency_overrides[get_settings] = lambda: settings(web_origin="https://app.test")
    try:
        async with AsyncClient(
            transport=ASGITransport(app), base_url="https://app.test"
        ) as browser:
            response = await browser.post(
                "/api/v1/auth/instagram/start", headers={"Origin": "https://app.test"}
            )
            assert response.status_code == 200
            cookie = response.headers["set-cookie"]
            for attribute in ("HttpOnly", "Secure", "SameSite=lax", "Path=/"):
                assert attribute in cookie
            assert "Domain=" not in cookie
            authorization_url: str = response.json()["authorization_url"]
            state = parse_qs(urlsplit(authorization_url).query)["state"][0]
            response = await browser.post(
                "/api/v1/auth/instagram/complete",
                headers={"Origin": "https://app.test"},
                json={"state": state, "code": "test-proof"},
            )
            assert response.status_code == 409
            assert response.json() == {"status": "INSTAGRAM_SIGNUP_NOT_YET_ENABLED"}
            persistence.complete.assert_not_called()
            response = await browser.post(
                "/api/v1/auth/instagram/complete",
                headers={"Origin": "https://app.test"},
                json={"state": state, "code": "test-proof"},
            )
            assert response.status_code == 400
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("flag", ["instagram_auth_enabled", "instagram_auth_signup_enabled"])
def test_probe_and_login_modes_are_mutually_exclusive(flag: str) -> None:
    with pytest.raises(ValidationError, match="probe cannot issue"):
        settings(**{"instagram_identity_probe_enabled": True, flag: True})


@pytest.mark.asyncio
@pytest.mark.parametrize("legal_required", [False, True])
async def test_login_sets_existing_session_cookie_policy(legal_required: bool) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from httpx import ASGITransport, AsyncClient

    from app.api.routes.auth_instagram import get_instagram_auth
    from app.config import get_settings
    from app.identity.contracts import UserSession
    from app.identity.instagram import InstagramIssuedSession
    from app.identity.security import csrf_token, digest
    from app.main import app

    auth, persistence, _ = service(login=True)
    secret = new_secret()
    now = datetime.now(UTC)
    persistence.complete.return_value = InstagramIssuedSession(
        UserSession(
            uuid4(),
            uuid4(),
            digest("session", secret),
            digest("csrf", csrf_token(secret)),
            now,
            now,
            now + timedelta(days=7),
        ),
        secret,
        legal_required=legal_required,
    )
    app.dependency_overrides[get_instagram_auth] = lambda: auth
    app.dependency_overrides[get_settings] = lambda: settings(web_origin="https://app.test")
    try:
        async with AsyncClient(
            transport=ASGITransport(app), base_url="https://app.test"
        ) as browser:
            start = await browser.post(
                "/api/v1/auth/instagram/start", headers={"Origin": "https://app.test"}
            )
            authorization_url: str = start.json()["authorization_url"]
            state = parse_qs(urlsplit(authorization_url).query)["state"][0]
            response = await browser.post(
                "/api/v1/auth/instagram/complete",
                headers={"Origin": "https://app.test"},
                json={"state": state, "code": "test-proof"},
            )
            assert response.status_code == 200
            cookies = response.headers.get_list("set-cookie")
            session_cookie = next(
                value for value in cookies if value.startswith("__Host-superapp_session=")
            )
            for attribute in ("HttpOnly", "Secure", "SameSite=lax", "Path=/", "expires="):
                assert attribute in session_cookie
            assert "Domain=" not in session_cookie
            if legal_required:
                assert secret not in session_cookie
                pending_cookie = next(
                    value for value in cookies if value.startswith("__Host-sb_legal=")
                )
                assert secret in pending_cookie and "Max-Age=600" in pending_cookie
                for attribute in ("HttpOnly", "Secure", "SameSite=lax", "Path=/"):
                    assert attribute in pending_cookie
            assert response.json() == {
                "authenticated": not legal_required,
                "legal_required": legal_required,
                "instagram_connection": "requires_credential_upgrade",
            }
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_adapter_emits_only_sanitized_evidence_after_consistent_exchange() -> None:
    evidence: list[InstagramIdentityEvidence] = []
    adapter = provider(client(), evidence_sink=evidence.append)
    result = await adapter.exchange_code("test-proof", "https://app.test/callback")
    assert len(evidence) == 1
    assert evidence[0].profile_id == result.identity.subject_id
    assert evidence[0].profile_user_id == result.provider_account_id
    assert evidence[0].token_response_user_id_present
    assert not (
        {"access_token", "refresh_token", "code", "state", "client_secret"}
        & asdict(evidence[0]).keys()
    )


@pytest.mark.asyncio
async def test_shared_redis_state_roundtrip_preserves_login_browser_binding() -> None:
    from datetime import UTC, datetime, timedelta
    from typing import cast
    from uuid import UUID

    from redis.asyncio import Redis

    from app.identity.security import digest
    from app.infrastructure.oauth_redis import RedisOAuthStateStore
    from app.social.application.connection_dtos import OAuthState
    from test_redis_oauth_state_store import FakeRedis

    store = RedisOAuthStateStore(cast(Redis, FakeRedis()))
    state = OAuthState(
        value=new_secret(),
        provider="instagram",
        creator_id=UUID(int=0),
        purpose="instagram_login",
        redirect_uri="https://app.test/callback",
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
        browser_binding_digest=digest("instagram-binding", new_secret()),
    )
    await store.create(state)
    assert await store.consume(state.value, now=datetime.now(UTC)) == state
    assert await store.consume(state.value, now=datetime.now(UTC)) is None


def verified_real_settings() -> dict[str, Any]:
    import base64

    from pydantic import SecretStr

    return {
        "instagram_auth_enabled": True,
        "instagram_auth_signup_enabled": True,
        "instagram_integration_mode": "real",
        "instagram_contract_verified": True,
        "instagram_login_subject_verified": True,
        "instagram_app_id": "test-app-id",
        "instagram_app_secret": SecretStr("test-only"),
        "token_vault_master_key": SecretStr(base64.urlsafe_b64encode(bytes(32)).decode()),
        "web_origin": "https://app.test",
        "instagram_redirect_uri": "https://app.test/connect/instagram/callback",
        "instagram_authorization_url": (
            "https://www.instagram.com/business/login?client_id=test-app-id&"
            "redirect_uri=https%3A%2F%2Fapp.test%2Fconnect%2Finstagram%2Fcallback&"
            "response_type=code&scope=instagram_business_basic%2Cinstagram_business_manage_insights"
        ),
    }


def test_all_attestations_allow_explicit_signup_configuration_without_changing_defaults() -> None:
    assert settings(**verified_real_settings()).instagram_auth_signup_enabled
    default = settings()
    assert not default.instagram_auth_enabled
    assert not default.instagram_auth_signup_enabled
    assert not default.instagram_login_subject_verified
    assert not default.instagram_identity_probe_enabled


@pytest.mark.asyncio
async def test_expired_login_state_and_concurrent_proof_reuse_fail_closed() -> None:
    import asyncio
    from datetime import UTC, datetime, timedelta

    auth, _, states = service()
    binding = new_secret()
    start = await auth.start(binding)
    stored = await states.consume(start.state, now=datetime.now(UTC))
    assert stored is not None
    await states.create(replace(stored, expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    with pytest.raises(OAuthStateError):
        await auth.complete(start.state, "test-proof", binding, "")
    start = await auth.start(binding)
    results = await asyncio.gather(
        *(auth.complete(start.state, "test-proof", binding, "") for _ in range(2)),
        return_exceptions=True,
    )
    assert sum(isinstance(result, InstagramSignupNotEnabled) for result in results) == 1
    assert sum(isinstance(result, OAuthStateError) for result in results) == 1
