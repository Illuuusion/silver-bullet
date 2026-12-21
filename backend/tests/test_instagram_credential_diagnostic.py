"""Credential diagnostics are bounded, sanitized and cannot activate connections."""

import asyncio
import json
import logging
from dataclasses import replace

import httpx
import pytest

from app.infrastructure.platforms.instagram.credential_diagnostic import (
    InstagramCredentialDiagnostic,
)
from app.infrastructure.platforms.instagram.oauth import (
    LONG_TOKEN_SECONDS,
    MAX_TOKEN_LIFETIME_SECONDS,
    MIN_LONG_TOKEN_LIFETIME_SECONDS,
    HttpxInstagramHttpClient,
    InstagramOAuthAdapterError,
    InstagramOAuthConfig,
)
from test_instagram_oauth_adapter import FakeInstagramHttpClient

PROFILE: dict[str, object] = {"id": "111", "user_id": "222"}
TOKEN: dict[str, object] = {
    "access_token": "987654321",
    "token_type": "bearer",
    "expires_in": LONG_TOKEN_SECONDS,
}
MEDIA: dict[str, object] = {
    "data": [{"id": "444", "media_product_type": "REELS", "media_type": "VIDEO"}]
}
INSIGHTS: dict[str, object] = {"data": [{"name": "views", "values": [{"value": 0}]}]}
EMPTY_INSIGHTS: list[dict[str, object]] = [
    {"data": []},
    {"data": [{"name": "unknown"}]},
    {"data": [{"name": "views", "values": []}]},
]


def config() -> InstagramOAuthConfig:
    return InstagramOAuthConfig(
        app_id="test-app-id",
        app_secret="test-app-secret",
        graph_api_version="v25.0",
        authorization_url="https://www.instagram.com/oauth/authorize",
        token_url="https://api.instagram.com/oauth/access_token",
        graph_base_url="https://graph.instagram.com",
    )


def inspect(responses: list[dict[str, object] | Exception]):
    client = FakeInstagramHttpClient(responses)
    diagnostic = InstagramCredentialDiagnostic(config(), client)
    evidence = asyncio.run(
        diagnostic.inspect("123456789", expected_subject="111", expected_resource="222")
    )
    return evidence, client


def test_exact_exchange_query_and_sanitized_identity_permission_evidence() -> None:
    evidence, client = inspect([PROFILE, TOKEN, PROFILE, MEDIA, INSIGHTS])
    assert client.requests[1] == (
        "GET",
        "https://graph.instagram.com/access_token",
        {
            "grant_type": "ig_exchange_token",
            "client_secret": "test-app-secret",
            "access_token": "123456789",
        },
        None,
    )
    assert evidence.exchange_http_success
    assert evidence.response_field_names == ("access_token", "expires_in", "token_type")
    assert evidence.access_token_present and evidence.token_type_valid
    assert evidence.expires_in_present and evidence.expires_in_type == "integer"
    assert evidence.expiry_consistent_with_60_days
    assert evidence.returned_token_same is False
    assert evidence.profile_id_same and evidence.profile_user_id_same
    assert evidence.insights_capability_verified
    assert evidence.basic_capability_verified and evidence.insights_capability_verified
    assert all("/permissions" not in request[1] for request in client.requests)
    assert client.requests[3][1].endswith("/222/media")
    assert client.requests[3][2] is not None and client.requests[3][2]["limit"] == "10"
    assert client.requests[4][1].endswith("/444/insights")
    assert not evidence.diagnostic_succeeded  # ownership fence is caller responsibility
    serialized = json.dumps(evidence.sanitized())
    for private in ("123456789", "987654321", "111", "222", "test-app-secret"):
        assert private not in serialized
    assert all("refresh_access_token" not in request[1] for request in client.requests)


@pytest.mark.parametrize(
    "token", ["alphabetic", "abc123._-+/=", "IGAA" + "aB9Z" * 64, "  opaque 中.token  ", "x" * 8192]
)
def test_opaque_exchange_token_is_preserved_and_never_exposed(
    token: str, caplog: pytest.LogCaptureFixture
) -> None:
    evidence, client = inspect(
        [PROFILE, {**TOKEN, "access_token": token}, PROFILE, MEDIA, INSIGHTS]
    )
    assert evidence.profile_id_same and evidence.profile_user_id_same
    assert evidence.insights_capability_verified
    assert client.requests[2][2] == {"fields": "id,user_id", "access_token": token}
    assert token not in json.dumps(evidence.sanitized())
    assert caplog.text == ""


@pytest.mark.parametrize(
    "field,value",
    [
        ("access_token", None),
        ("access_token", ""),
        ("access_token", 123),
        ("access_token", True),
        ("access_token", []),
        ("access_token", {}),
        ("access_token", " \t\n"),
        ("access_token", "x" * 8193),
        ("token_type", "invalid"),
        ("expires_in", None),
        ("expires_in", True),
        ("expires_in", "5184000"),
        ("expires_in", -1),
        ("expires_in", 0),
        ("expires_in", 3600),
        ("expires_in", 1.5),
        ("expires_in", MIN_LONG_TOKEN_LIFETIME_SECONDS - 1),
        ("expires_in", MAX_TOKEN_LIFETIME_SECONDS + 1),
        ("expires_in", 10**100),
    ],
)
def test_invalid_exchange_never_looks_up_new_profile(field: str, value: object) -> None:
    evidence, client = inspect([PROFILE, {**TOKEN, field: value}])
    assert not evidence.diagnostic_succeeded
    assert evidence.profile_id_same is None and len(client.requests) == 2


@pytest.mark.parametrize(
    "lifetime",
    [
        5_184_000,
        5_183_944,
        5_184_000 - 120,
        5_184_000 - 7200,
        5_184_000 + 120,
        MIN_LONG_TOKEN_LIFETIME_SECONDS,
        MAX_TOKEN_LIFETIME_SECONDS,
    ],
)
def test_long_lifetime_policy_continues_to_capability_checks(
    lifetime: int, caplog: pytest.LogCaptureFixture
) -> None:
    evidence, client = inspect(
        [PROFILE, {**TOKEN, "expires_in": lifetime}, PROFILE, MEDIA, INSIGHTS]
    )
    assert evidence.expiry_consistent_with_60_days
    assert evidence.insights_capability_verified and len(client.requests) == 5
    assert "expires_in" not in evidence.sanitized()  # no numeric lifetime output
    assert caplog.text == ""


@pytest.mark.parametrize("missing", ["access_token", "token_type", "expires_in"])
def test_missing_required_exchange_field_fails_closed(missing: str) -> None:
    evidence, client = inspect(
        [PROFILE, {key: value for key, value in TOKEN.items() if key != missing}]
    )
    assert not evidence.diagnostic_succeeded and len(client.requests) == 2


@pytest.mark.parametrize("field", ["id", "user_id"])
def test_identity_changed_before_or_after_exchange_fails_closed(field: str) -> None:
    changed = {**PROFILE, field: "333"}
    evidence, client = inspect([changed])
    assert not evidence.exchange_http_success and len(client.requests) == 1
    evidence, client = inspect([PROFILE, TOKEN, changed])
    assert not evidence.diagnostic_succeeded and len(client.requests) == 3
    assert not (evidence.profile_id_same and evidence.profile_user_id_same)


@pytest.mark.parametrize("media", [{"data": []}, {"data": [{"media_type": "IMAGE"}]}])
def test_missing_reels_is_not_permission_denial(media: dict[str, object]) -> None:
    evidence, client = inspect([PROFILE, TOKEN, PROFILE, media])
    assert evidence.basic_capability_verified
    assert evidence.insights_not_testable
    assert not evidence.insights_request_executed
    assert evidence.insights_auth_error is False
    assert not evidence.insights_capability_verified
    assert len(client.requests) == 4


@pytest.mark.parametrize(
    "insights",
    EMPTY_INSIGHTS,
)
def test_empty_insights_does_not_prove_capability(insights: dict[str, object]) -> None:
    evidence, _ = inspect([PROFILE, TOKEN, PROFILE, MEDIA, insights])
    assert evidence.insights_request_executed and evidence.insights_http_success
    assert not evidence.insights_capability_verified
    assert evidence.insights_response_valid


@pytest.mark.parametrize(
    "kind,status,classification,auth",
    [
        ("authentication_or_permission_failure", 403, "provider", True),
        ("network_failure", None, "network", None),
        ("malformed_response", None, "parser", None),
        ("provider_failure", 400, "provider", None),
    ],
)
def test_safe_insights_failure_classification(
    kind: str, status: int | None, classification: str, auth: bool | None
) -> None:
    evidence, _ = inspect(
        [PROFILE, TOKEN, PROFILE, MEDIA, InstagramOAuthAdapterError(kind, status_code=status)]
    )
    assert evidence.insights_request_executed
    assert not evidence.insights_capability_verified
    assert evidence.failure_phase == "insights"
    assert evidence.failure_classification == classification
    assert evidence.failure_http_status == status
    assert evidence.insights_auth_error is auth
    assert not evidence.insights_not_testable


def test_same_token_accepted_unknown_response_keys_not_echoed() -> None:
    evidence, _ = inspect(
        [
            PROFILE,
            {**TOKEN, "access_token": "123456789", "private-key": "private-value"},
            PROFILE,
            MEDIA,
            INSIGHTS,
        ]
    )
    assert evidence.returned_token_same is True
    assert evidence.insights_capability_verified
    assert "private" not in json.dumps(evidence.sanitized())


@pytest.mark.parametrize("phase", range(5))
def test_provider_failure_at_any_phase_returns_only_safe_evidence(phase: int) -> None:
    responses: list[dict[str, object] | Exception] = [PROFILE, TOKEN, PROFILE, MEDIA, INSIGHTS]
    responses[phase] = InstagramOAuthAdapterError("provider_failure")
    evidence, client = inspect(responses[: phase + 1])
    assert not evidence.diagnostic_succeeded and len(client.requests) == phase + 1


def test_pinned_graph_host() -> None:
    client = FakeInstagramHttpClient([])
    with pytest.raises(InstagramOAuthAdapterError):
        InstagramCredentialDiagnostic(
            replace(config(), graph_base_url="https://elsewhere.test"), client
        )


@pytest.mark.asyncio
async def test_overall_deadline_returns_safe_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    original_timeout = asyncio.timeout

    def immediate_timeout(delay: float | None) -> asyncio.Timeout:
        return original_timeout(0)

    async def delayed_profile(token: str) -> dict[str, object]:
        await asyncio.sleep(1)
        return PROFILE

    diagnostic = InstagramCredentialDiagnostic(config(), FakeInstagramHttpClient([]))
    monkeypatch.setattr(asyncio, "timeout", immediate_timeout)
    monkeypatch.setattr(diagnostic, "_profile", delayed_profile)
    evidence = await diagnostic.inspect(
        "private-token-marker", expected_subject="111", expected_resource="222"
    )
    assert evidence.failure_phase == "overall_deadline"
    assert evidence.failure_classification == "network"
    assert not evidence.diagnostic_succeeded
    assert "private-token-marker" not in json.dumps(evidence.sanitized())


def test_real_httpx_query_logging_suppressed_outside_application_lifespan(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    for name in ("httpx", "httpcore", "httpcore.connection"):
        logging.getLogger(name).disabled = False
        logging.getLogger(name).setLevel(logging.DEBUG)

    def response(request: httpx.Request) -> httpx.Response:
        assert request.url.params["access_token"] == "private-token-marker"
        logging.getLogger("httpcore.connection").debug("%s", request.url)
        return httpx.Response(200, json=TOKEN)

    client = HttpxInstagramHttpClient(timeout_seconds=1, transport=httpx.MockTransport(response))
    asyncio.run(
        client.request_json(
            "GET",
            "https://graph.instagram.com/access_token",
            params={
                "access_token": "private-token-marker",
                "client_secret": "private-secret-marker",
            },
        )
    )
    assert "private-token-marker" not in caplog.text
    assert "private-secret-marker" not in caplog.text


def test_cli_requires_private_environment_without_loading_dotenv(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.dev.instagram_credential_upgrade import run

    monkeypatch.setenv("RUN_REAL_INSTAGRAM_UPGRADE_DIAGNOSTIC", "1")
    monkeypatch.delenv("APP_INSTAGRAM_APP_SECRET", raising=False)
    from uuid import UUID

    assert asyncio.run(run(UUID("00000000-0000-4000-8000-000000000001"))) == 2
    assert "dotenv disabled" in capsys.readouterr().out


def test_cli_missing_explicit_connection_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    from app.dev.instagram_credential_upgrade import run

    assert asyncio.run(run()) == 2
    assert capsys.readouterr().out == "BLOCKED: explicit --connection-id required\n"
