from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest

from app.infrastructure.platforms.instagram.identity_probe import InstagramIdentityEvidence
from app.infrastructure.platforms.instagram.oauth import (
    INSTAGRAM_REELS_INSIGHTS_SCOPES,
    InstagramOAuthAdapterError,
    InstagramOAuthConfig,
    InstagramOAuthProvider,
)
from app.social.application.connection_dtos import AuthorizationRequest


class FakeInstagramHttpClient:
    def __init__(self, responses: list[dict[str, object] | Exception]) -> None:
        self._responses = responses
        self.requests: list[tuple[str, str, dict[str, str] | None, dict[str, str] | None]] = []

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> dict[str, object]:
        self.requests.append((method, url, params, data))
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def provider(
    client: FakeInstagramHttpClient,
    *,
    evidence_sink: Callable[[InstagramIdentityEvidence], None] | None = None,
) -> InstagramOAuthProvider:
    return InstagramOAuthProvider(
        InstagramOAuthConfig(
            app_id="test-app-id",
            app_secret="test-app-secret",
            graph_api_version="v25.0",
            authorization_url=(
                "https://www.instagram.com/business/login?client_id=test-app-id&"
                "redirect_uri=https%3A%2F%2Fapp.test%2Fcallback&response_type=code&"
                "scope=instagram_business_basic%2Cinstagram_business_manage_insights"
            ),
            token_url="https://api.instagram.com/oauth/access_token",
            graph_base_url="https://graph.instagram.com",
        ),
        client,
        evidence_sink=evidence_sink,
    )


def run[ResultT](coroutine: Coroutine[object, object, ResultT]) -> ResultT:
    return asyncio.run(coroutine)


def test_authorization_url_uses_instagram_login_parameters_and_minimum_scopes() -> None:
    adapter = provider(FakeInstagramHttpClient([]))
    result = run(
        adapter.build_authorization_request(
            AuthorizationRequest(
                state="csrf-state",
                redirect_uri="https://app.test/callback",
                scopes=INSTAGRAM_REELS_INSIGHTS_SCOPES,
            )
        )
    )

    parsed = urlparse(result.url)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "www.instagram.com"
    assert query == {
        "client_id": ["test-app-id"],
        "redirect_uri": ["https://app.test/callback"],
        "response_type": ["code"],
        "scope": ["instagram_business_basic,instagram_business_manage_insights"],
        "state": ["csrf-state"],
    }


def test_code_exchange_extends_token_and_maps_identity() -> None:
    client = FakeInstagramHttpClient(
        [
            {
                "access_token": "short-token",
                "user_id": 7777,
                "permissions": ["instagram_business_basic"],
            },
            {"id": "17841400000000000", "user_id": "9001", "username": "sanitized_creator"},
            {"access_token": "long-token", "token_type": "bearer", "expires_in": 5_184_000},
            {"id": "17841400000000000", "user_id": "9001", "username": "sanitized_creator"},
        ]
    )
    before = datetime.now(UTC)
    result = run(provider(client).exchange_code("authorization-code", "https://app.test/callback"))

    assert result.identity.subject_id == "17841400000000000"
    assert result.identity.issuer == "test-app-id"
    assert result.provider_account_id == "9001"
    assert result.tokens.access_token == "long-token"
    assert result.tokens.refresh_token is None
    assert result.tokens.granted_scopes == ("instagram_business_basic",)
    assert result.tokens.access_token_expires_at is not None
    assert result.tokens.access_token_expires_at >= before + timedelta(days=59)
    assert client.requests[0] == (
        "POST",
        "https://api.instagram.com/oauth/access_token",
        None,
        {
            "client_id": "test-app-id",
            "client_secret": "test-app-secret",
            "grant_type": "authorization_code",
            "redirect_uri": "https://app.test/callback",
            "code": "authorization-code",
        },
    )
    assert client.requests[2][2] == {
        "grant_type": "ig_exchange_token",
        "client_secret": "test-app-secret",
        "access_token": "short-token",
    }
    assert client.requests[3][2] == {
        "fields": "id,user_id,username,name,account_type,profile_picture_url",
        "access_token": "long-token",
    }


def test_malformed_token_response_is_sanitized() -> None:
    adapter = provider(FakeInstagramHttpClient([{"permissions": []}]))

    with pytest.raises(InstagramOAuthAdapterError, match="malformed_response") as error:
        run(adapter.exchange_code("authorization-code-secret", "https://app.test/callback"))

    assert "authorization-code-secret" not in str(error.value)


@pytest.mark.parametrize("phase", ["short", "login", "long", "refresh"])
@pytest.mark.parametrize(
    "token",
    ["alphabetic", "abc123._-+/=", "IGAA" + "aB9Z" * 64, "  opaque 中.token  ", "x" * 8192],
)
def test_opaque_tokens_preserved_in_every_exchange_path(phase: str, token: str) -> None:
    profile: dict[str, object] = {"id": "111", "user_id": "222"}
    response: dict[str, object] = {
        "access_token": token,
        "user_id": "111",
        "token_type": "bearer",
        "expires_in": 5_184_000,
    }
    if phase == "refresh":
        client = FakeInstagramHttpClient([response, profile])
        result = run(provider(client).refresh_token("existing-token"))
    elif phase == "login":
        client = FakeInstagramHttpClient([response, profile])
        result = run(provider(client).exchange_login_code("code", "https://app.test/callback"))
    else:
        short = response if phase == "short" else {**response, "access_token": "short-token"}
        client = FakeInstagramHttpClient([short, profile, response, profile])
        result = run(provider(client).exchange_code("code", "https://app.test/callback"))
        if phase == "short":
            assert client.requests[1][2] == {
                "fields": "id,user_id,username,name,account_type,profile_picture_url",
                "access_token": token,
            }
    assert result.tokens.access_token == token


@pytest.mark.parametrize("phase", ["short", "login", "long", "refresh"])
@pytest.mark.parametrize("token", ["", " \t\n", None, 123, True, [], {}, "x" * 8193])
def test_invalid_tokens_fail_safely_in_every_exchange_path(
    phase: str, token: object, caplog: pytest.LogCaptureFixture
) -> None:
    response: dict[str, object] = {"access_token": token, "user_id": "111"}
    responses: list[dict[str, object] | Exception] = (
        [
            {"access_token": "short-token", "user_id": "111"},
            {"id": "111", "user_id": "222"},
            response,
        ]
        if phase == "long"
        else [response]
    )
    client = FakeInstagramHttpClient(responses)
    adapter = provider(client)
    with pytest.raises(InstagramOAuthAdapterError) as error:
        if phase == "refresh":
            run(adapter.refresh_token("existing-token"))
        elif phase == "login":
            run(adapter.exchange_login_code("code", "https://app.test/callback"))
        else:
            run(adapter.exchange_code("code", "https://app.test/callback"))
    assert str(error.value) == "OAuth provider failure: malformed_response"
    assert caplog.text == ""
    assert len(client.requests) == (3 if phase == "long" else 1)


def test_provider_error_is_sanitized() -> None:
    provider_error = InstagramOAuthAdapterError("invalid_authorization_code", status_code=400)
    adapter = provider(FakeInstagramHttpClient([provider_error]))

    with pytest.raises(InstagramOAuthAdapterError) as error:
        run(adapter.exchange_code("authorization-code-secret", "https://app.test/callback"))

    assert error.value.kind == "invalid_authorization_code"
    assert "authorization-code-secret" not in str(error.value)


def test_refresh_maps_expiration_and_identity() -> None:
    client = FakeInstagramHttpClient(
        [
            {"access_token": "refreshed-token", "token_type": "bearer", "expires_in": 5_184_000},
            {"id": "17841400000000000", "user_id": "9001", "username": "sanitized_creator"},
        ]
    )
    result = run(provider(client).refresh_token("existing-long-token"))

    assert result.identity.subject_id == "17841400000000000"
    assert result.identity.issuer == "test-app-id"
    assert result.provider_account_id == "9001"
    assert result.tokens.access_token == "refreshed-token"
    assert result.tokens.access_token_expires_at is not None
    assert client.requests[0] == (
        "GET",
        "https://graph.instagram.com/refresh_access_token",
        {"grant_type": "ig_refresh_token", "access_token": "existing-long-token"},
        None,
    )


@pytest.mark.parametrize("phase", ["long", "refresh"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("token_type", None),
        ("token_type", "Bearer"),
        ("token_type", 1),
        ("expires_in", None),
        ("expires_in", True),
        ("expires_in", "5184000"),
        ("expires_in", 1.5),
        ("expires_in", 0),
        ("expires_in", -1),
        ("expires_in", 3600),
        ("expires_in", 59 * 86400 - 1),
        ("expires_in", 61 * 86400 + 1),
        ("expires_in", 10**100),
    ],
)
def test_long_and_refresh_metadata_fail_closed(phase: str, field: str, value: object) -> None:
    response: dict[str, object] = {
        "access_token": "private-opaque-marker",
        "token_type": "bearer",
        "expires_in": 5_184_000,
        field: value,
    }
    responses: list[dict[str, object] | Exception] = (
        [
            {"access_token": "short-token", "user_id": "111"},
            {"id": "111", "user_id": "222"},
            response,
        ]
        if phase == "long"
        else [response]
    )
    client = FakeInstagramHttpClient(responses)
    with pytest.raises(InstagramOAuthAdapterError) as error:
        if phase == "long":
            run(provider(client).exchange_code("code", "https://app.test/callback"))
        else:
            run(provider(client).refresh_token("existing-token"))
    assert str(error.value) == "OAuth provider failure: malformed_response"
    assert len(client.requests) == (3 if phase == "long" else 1)


@pytest.mark.parametrize("phase", ["long", "refresh"])
@pytest.mark.parametrize(
    "lifetime",
    [
        59 * 86400,
        5_184_000 - 7200,
        5_183_944,
        5_184_000 - 120,
        5_184_000,
        5_184_000 + 120,
        61 * 86400,
    ],
)
def test_long_and_refresh_accept_positive_bounded_lifetime(phase: str, lifetime: int) -> None:
    response: dict[str, object] = {
        "access_token": "opaque-marker",
        "token_type": "bearer",
        "expires_in": lifetime,
    }
    profile: dict[str, object] = {"id": "111", "user_id": "222"}
    responses: list[dict[str, object] | Exception] = (
        [{"access_token": "short-token", "user_id": "111"}, profile, response, profile]
        if phase == "long"
        else [response, profile]
    )
    adapter = provider(FakeInstagramHttpClient(responses))
    before = datetime.now(UTC)
    result = run(
        adapter.exchange_code("code", "https://app.test/callback")
        if phase == "long"
        else adapter.refresh_token("existing-token")
    )
    assert result.tokens.access_token_expires_at is not None
    after = datetime.now(UTC)
    assert before + timedelta(seconds=lifetime) <= result.tokens.access_token_expires_at
    assert result.tokens.access_token_expires_at <= after + timedelta(seconds=lifetime)


@pytest.mark.parametrize("phase", ["short", "login"])
@pytest.mark.parametrize(
    "field,value", [("expires_in", None), ("expires_in", 0), ("token_type", "Bearer")]
)
def test_supplied_short_token_metadata_is_strict(phase: str, field: str, value: object) -> None:
    response: dict[str, object] = {"access_token": "opaque-marker", "user_id": "111", field: value}
    client = FakeInstagramHttpClient([response, {"id": "111", "user_id": "222"}])
    adapter = provider(client)
    with pytest.raises(InstagramOAuthAdapterError) as error:
        run(
            adapter.exchange_code("code", "https://app.test/callback")
            if phase == "short"
            else adapter.exchange_login_code("code", "https://app.test/callback")
        )
    assert str(error.value) == "OAuth provider failure: malformed_response"


def test_revoke_is_local_only_for_instagram_login() -> None:
    client = FakeInstagramHttpClient([])
    run(provider(client).revoke("long-token"))
    assert not client.requests


def test_account_discovery_maps_instagram_profile_to_neutral_dto() -> None:
    client = FakeInstagramHttpClient(
        [
            {
                "id": "17841400000000000",
                "user_id": "9001",
                "username": "sanitized_creator",
                "name": "Sanitized Creator",
                "account_type": "CREATOR",
            }
        ]
    )

    account = run(provider(client).discover_account("long-token"))

    assert account.provider == "instagram"
    assert account.provider_account_id == "9001"
    assert account.identity and account.identity.subject_id == "17841400000000000"
    assert account.identity.issuer == "test-app-id"
    assert account.handle == "sanitized_creator"
    assert account.display_name == "Sanitized Creator"
    assert account.account_type == "CREATOR"
    assert account.raw_payload["username"] == "sanitized_creator"
    assert client.requests[0][2] == {
        "fields": "id,user_id,username,name,account_type,profile_picture_url",
        "access_token": "long-token",
    }


def test_account_discovery_rejects_malformed_profile_without_token_leakage() -> None:
    adapter = provider(FakeInstagramHttpClient([{"id": "17841400000000000", "username": 42}]))

    with pytest.raises(InstagramOAuthAdapterError, match="malformed_response") as error:
        run(adapter.discover_account("long-token-secret"))

    assert "long-token-secret" not in str(error.value)


def test_media_listing_maps_only_reels_and_propagates_the_cursor() -> None:
    client = FakeInstagramHttpClient(
        [
            {
                "data": [
                    {
                        "id": "reel-1",
                        "media_type": "VIDEO",
                        "media_product_type": "REELS",
                        "caption": "A Reel",
                        "permalink": "https://www.instagram.com/reel/reel-1/",
                        "timestamp": "2026-09-06T10:00:00+0000",
                        "video_duration": 12.5,
                        "media_url": "https://cdn.example/reel.mp4",
                        "thumbnail_url": "https://cdn.example/reel.jpg",
                    },
                    {
                        "id": "feed-video-1",
                        "media_type": "VIDEO",
                        "media_product_type": "FEED",
                    },
                ],
                "paging": {
                    "cursors": {"after": "next-cursor"},
                    "next": "https://graph.instagram.com/next",
                },
            }
        ]
    )

    page = run(
        provider(client).list_content_page(
            "long-token", "17841400000000000", cursor="current-cursor", page_size=25
        )
    )

    assert len(page.items) == 1
    assert page.items[0].provider_content_id == "reel-1"
    assert page.items[0].kind == "short_video"
    assert page.items[0].provider_account_id == "17841400000000000"
    assert page.items[0].duration_seconds is None
    assert page.items[0].media_url == "https://cdn.example/reel.mp4"
    assert page.items[0].thumbnail_url == "https://cdn.example/reel.jpg"
    assert page.next_cursor == "next-cursor"
    assert client.requests[0] == (
        "GET",
        "https://graph.instagram.com/v25.0/17841400000000000/media",
        {
            "fields": (
                "id,caption,media_type,media_product_type,permalink,timestamp,"
                "thumbnail_url,media_url,username,like_count,comments_count"
            ),
            "access_token": "long-token",
            "after": "current-cursor",
            "limit": "25",
        },
        None,
    )


def test_media_listing_handles_terminal_pages_and_sanitizes_bad_responses() -> None:
    terminal_page = run(
        provider(FakeInstagramHttpClient([{"data": []}])).list_content_page(
            "long-token", "17841400000000000", cursor=None, page_size=None
        )
    )
    assert terminal_page.items == ()
    assert terminal_page.next_cursor is None

    adapter = provider(FakeInstagramHttpClient([{"data": {}}]))
    with pytest.raises(InstagramOAuthAdapterError, match="malformed_response") as error:
        run(
            adapter.list_content_page(
                "long-token-secret", "17841400000000000", cursor=None, page_size=None
            )
        )
    assert "long-token-secret" not in str(error.value)


def test_reel_insights_maps_supported_metrics_and_skips_missing_values() -> None:
    client = FakeInstagramHttpClient(
        [
            {
                "data": [
                    {"name": "views", "period": "lifetime", "values": [{"value": 1200}]},
                    {"name": "saved", "period": "lifetime", "values": [{"value": 30}]},
                    {
                        "name": "ig_reels_video_view_total_time",
                        "period": "lifetime",
                        "values": [{"value": 23400}],
                    },
                    {
                        "name": "ig_reels_avg_watch_time",
                        "period": "lifetime",
                        "values": [{"value": 825}],
                    },
                    {"name": "reels_skip_rate", "period": "lifetime", "values": []},
                ]
            }
        ]
    )
    result = run(provider(client).get_content_metrics("long-token", "reel-1"))
    assert [(item.metric_name, item.metric_value) for item in result.observations] == [
        ("views", 1200),
        ("saves", 30),
        ("watch_time_total_ms", 23400),
        ("watch_time_average_ms", 825),
    ]
    assert client.requests[0][1] == "https://graph.instagram.com/v25.0/reel-1/insights"
    assert client.requests[0][2] is not None
    assert "ig_reels_avg_watch_time" in client.requests[0][2]["metric"]
    assert "ig_reels_video_view_total_time" in client.requests[0][2]["metric"]


def test_reel_insights_rejects_malformed_values_without_token_leakage() -> None:
    adapter = provider(
        FakeInstagramHttpClient([{"data": [{"name": "views", "values": [{"value": True}]}]}])
    )
    with pytest.raises(InstagramOAuthAdapterError, match="malformed_response") as error:
        run(adapter.get_content_metrics("long-token-secret", "reel-1"))
    assert "long-token-secret" not in str(error.value)


@pytest.mark.parametrize(
    "kind", ["authentication_or_permission_failure", "rate_limited", "timeout"]
)
def test_media_listing_preserves_sanitized_provider_errors(kind: str) -> None:
    adapter = provider(FakeInstagramHttpClient([InstagramOAuthAdapterError(kind)]))

    with pytest.raises(InstagramOAuthAdapterError) as error:
        run(
            adapter.list_content_page(
                "long-token-secret", "17841400000000000", cursor=None, page_size=None
            )
        )

    assert error.value.kind == kind
    assert "long-token-secret" not in str(error.value)


def test_unsupported_scope_does_not_construct_a_provider_url() -> None:
    adapter = provider(FakeInstagramHttpClient([]))
    with pytest.raises(InstagramOAuthAdapterError, match="unsupported_scope"):
        run(
            adapter.build_authorization_request(
                AuthorizationRequest(
                    state="csrf-state",
                    redirect_uri="https://app.test/callback",
                    scopes=("unrelated_permission",),
                )
            )
        )


@pytest.mark.parametrize(
    "status,body,kind",
    [
        (400, {}, "provider_rejected"),
        (403, {}, "authentication_or_permission_failure"),
        (500, {}, "provider_unavailable"),
        (302, {}, "unexpected_redirect"),
        (200, [], "malformed_response"),
        (200, {"error": {"message": "secret"}}, "provider_failure"),
    ],
)
def test_http_boundary_rejects_redirects_and_sanitizes_all_provider_failures(
    status: int, body: object, kind: str
) -> None:
    import httpx

    from app.infrastructure.platforms.instagram.oauth import HttpxInstagramHttpClient

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.extensions["timeout"] == {"connect": 2, "read": 2, "write": 2, "pool": 2}
        return httpx.Response(status, json=body, headers={"Location": "https://evil.test/token"})

    client = HttpxInstagramHttpClient(timeout_seconds=2, transport=httpx.MockTransport(handler))
    with pytest.raises(InstagramOAuthAdapterError) as error:
        run(
            client.request_json(
                "GET", "https://graph.instagram.com/me", params={"access_token": "secret"}
            )
        )
    assert error.value.kind == kind and "secret" not in str(error.value)
    assert len(requests) == (2 if kind == "provider_unavailable" else 1)


@pytest.mark.parametrize("failure", ["json", "timeout", "network"])
def test_http_boundary_malformed_json_timeout_and_network_do_not_leak(failure: str) -> None:
    import httpx

    from app.infrastructure.platforms.instagram.oauth import HttpxInstagramHttpClient

    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "timeout":
            raise httpx.ReadTimeout("private-token", request=request)
        if failure == "network":
            raise httpx.ConnectError("private-token", request=request)
        return httpx.Response(200, content=b"not-json-private-token")

    client = HttpxInstagramHttpClient(timeout_seconds=2, transport=httpx.MockTransport(handler))
    with pytest.raises(InstagramOAuthAdapterError) as error:
        run(
            client.request_json(
                "GET", "https://graph.instagram.com/me", params={"access_token": "private-token"}
            )
        )
    assert "private-token" not in str(error.value) and error.value.__suppress_context__


@pytest.mark.parametrize("change", ["redirect", "scopes", "client"])
def test_embed_url_contract_must_match_server_request(change: str) -> None:
    adapter = provider(FakeInstagramHttpClient([]))
    redirect = "https://evil.test/callback" if change == "redirect" else "https://app.test/callback"
    scopes = (
        ("instagram_business_basic",) if change == "scopes" else INSTAGRAM_REELS_INSIGHTS_SCOPES
    )
    if change == "client":
        adapter = InstagramOAuthProvider(
            InstagramOAuthConfig(
                app_id="different",
                app_secret="private",
                graph_api_version="v25.0",
                authorization_url="https://www.instagram.com/business/login?client_id=test-app-id",
                token_url="https://api.instagram.com/oauth/access_token",
                graph_base_url="https://graph.instagram.com",
            ),
            FakeInstagramHttpClient([]),
        )
    with pytest.raises(InstagramOAuthAdapterError, match="invalid_authorization_configuration"):
        run(
            adapter.build_authorization_request(
                AuthorizationRequest(state="state", redirect_uri=redirect, scopes=scopes)
            )
        )


@pytest.mark.parametrize(
    "failure", ["missing_subject", "missing_account", "long_subject", "long_node"]
)
def test_authorization_subject_and_profile_node_are_verified_independently(failure: str) -> None:
    short: dict[str, object] = {
        "access_token": "short",
        "user_id": 901,
        "permissions": ["instagram_business_basic"],
    }
    before: dict[str, object] = {"id": "canonical-node", "user_id": "901"}
    after: dict[str, object] = {"id": "canonical-node", "user_id": "901"}
    if failure == "missing_subject":
        short.pop("user_id")
    if failure == "missing_account":
        before.pop("user_id")
    if failure == "long_subject":
        after["user_id"] = "other"
    if failure == "long_node":
        after["id"] = "other-node"
    client = FakeInstagramHttpClient(
        [
            short,
            before,
            {"access_token": "long", "token_type": "bearer", "expires_in": 5_184_000},
            after,
        ]
    )
    with pytest.raises(InstagramOAuthAdapterError):
        run(provider(client).exchange_code("private-code", "https://app.test/callback"))


def test_profile_aliases_are_not_assumed_equal() -> None:
    client = FakeInstagramHttpClient(
        [
            {"access_token": "short", "user_id": 777, "permissions": []},
            {"id": "canonical-node", "user_id": "901", "ig_id": "third-alias"},
            {"access_token": "long", "token_type": "bearer", "expires_in": 5_184_000},
            {"id": "canonical-node", "user_id": "901", "ig_id": "third-alias"},
        ]
    )
    result = run(provider(client).exchange_code("code", "https://app.test/callback"))
    assert result.identity.subject_id == "canonical-node"
    assert not result.tokens.granted_scopes
    assert "short" not in repr(result.tokens) and "long" not in repr(result.tokens)


@pytest.mark.parametrize("field", ["id", "user_id"])
@pytest.mark.parametrize("invalid", [None, "", True, 0, -1, 1.5])
def test_discovery_requires_both_profile_identifiers(field: str, invalid: object) -> None:
    profile: dict[str, object] = {"id": "principal", "user_id": "account"}
    profile[field] = invalid
    with pytest.raises(InstagramOAuthAdapterError, match="malformed_response"):
        run(provider(FakeInstagramHttpClient([profile])).discover_account("private-token"))


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
@pytest.mark.parametrize("field", ["id", "user_id"])
def test_discovery_rejects_whitespace_identity_fields(blank: str, field: str) -> None:
    profile: dict[str, object] = {"id": "principal", "user_id": "resource"}
    profile[field] = blank
    with pytest.raises(InstagramOAuthAdapterError, match="malformed_response"):
        run(provider(FakeInstagramHttpClient([profile])).discover_account("credential"))


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_exchange_rejects_whitespace_token_identity(blank: str) -> None:
    with pytest.raises(InstagramOAuthAdapterError, match="malformed_response"):
        run(
            provider(
                FakeInstagramHttpClient([{"access_token": "credential", "user_id": blank}])
            ).exchange_code("code", "https://app.test/callback")
        )


def test_identity_validation_preserves_nonblank_identifier_exactly() -> None:
    account = run(
        provider(
            FakeInstagramHttpClient([{"id": " principal ", "user_id": " resource "}])
        ).discover_account("credential")
    )
    assert account.identity and account.identity.subject_id == " principal "
    assert account.provider_account_id == " resource "


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_blank_app_namespace_is_rejected(blank: str) -> None:
    with pytest.raises(InstagramOAuthAdapterError, match="invalid_authorization_configuration"):
        InstagramOAuthProvider(
            InstagramOAuthConfig(
                app_id=blank,
                app_secret="test-secret",
                graph_api_version="v25.0",
                authorization_url="https://www.instagram.com/business/login",
                token_url="https://api.instagram.com/oauth/access_token",
                graph_base_url="https://graph.instagram.com",
            )
        )


def test_discovery_retains_official_profile_picture_url_and_stable_identity() -> None:
    url = "https://cdn.example/profile.jpg?signed=private"
    client = FakeInstagramHttpClient(
        [
            {
                "id": "111",
                "user_id": "222",
                "username": "renamed",
                "profile_picture_url": url,
                "access_token": "must-not-persist",
            }
        ]
    )
    profile = run(provider(client).discover_account("server-only-token"))
    assert profile.provider_account_id == "222"
    assert profile.identity and profile.identity.subject_id == "111"
    assert profile.raw_payload["profile_picture_url"] == url
    assert "access_token" not in profile.raw_payload
    assert client.requests[0][2] is not None
    assert (
        client.requests[0][2]["fields"]
        == "id,user_id,username,name,account_type,profile_picture_url"
    )
