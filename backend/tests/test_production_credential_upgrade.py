"""Synthetic HTTP verifies the real production adapter's fail-closed contract."""

import pytest

from app.infrastructure.platforms.instagram.credential_upgrade import (
    InstagramCredentialUpgradeProvider,
)
from app.infrastructure.platforms.instagram.oauth import (
    InstagramOAuthAdapterError,
    InstagramOAuthConfig,
)
from app.infrastructure.platforms.instagram.recent_import import InstagramRecentImportProvider
from app.social.application.recent_import import is_eligible_import_content
from test_instagram_oauth_adapter import FakeInstagramHttpClient

PROFILE: dict[str, object] = {"id": "111", "user_id": "222"}
TOKEN: dict[str, object] = {
    "access_token": "synthetic-long",
    "token_type": "bearer",
    "expires_in": 60 * 86400,
}
MEDIA: dict[str, object] = {
    "data": [{"id": "444", "media_product_type": "REELS", "media_type": "VIDEO"}]
}
INSIGHTS: dict[str, object] = {"data": [{"name": "views", "values": [{"value": 0}]}]}


def config() -> InstagramOAuthConfig:
    return InstagramOAuthConfig(
        app_id="test-app-id",
        app_secret="test-app-secret",
        graph_api_version="v25.0",
        authorization_url="https://www.instagram.com/oauth/authorize",
        token_url="https://api.instagram.com/oauth/access_token",
        graph_base_url="https://graph.instagram.com",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("expiry", [59 * 86400, 60 * 86400 + 123, 61 * 86400])
async def test_upgrade_exact_lifetime_and_capabilities(expiry: int) -> None:
    client = FakeInstagramHttpClient([{**TOKEN, "expires_in": expiry}, PROFILE])
    provider = InstagramCredentialUpgradeProvider(config(), client)
    verified = await provider.upgrade(
        "synthetic-short", subject="111", resource="222", issuer="test-app-id"
    )
    assert verified.expires_in == expiry
    assert verified.contract_scopes == (
        "instagram_business_basic",
        "instagram_business_manage_insights",
    )
    assert verified.access_token not in repr(verified)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        {},
        {**TOKEN, "token_type": "Bearer"},
        {**TOKEN, "expires_in": True},
        {**TOKEN, "expires_in": 58 * 86400},
        {**TOKEN, "access_token": " "},
    ],
)
async def test_malformed_exchange_never_verifies(response: dict[str, object]) -> None:
    client = FakeInstagramHttpClient([response])
    with pytest.raises(InstagramOAuthAdapterError):
        await InstagramCredentialUpgradeProvider(config(), client).upgrade(
            "synthetic-short", subject="111", resource="222", issuer="test-app-id"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["identity", "resource"])
async def test_verification_fails_closed(phase: str) -> None:
    profile = {**PROFILE, "id" if phase == "identity" else "user_id": "333"}
    client = FakeInstagramHttpClient([TOKEN, profile])
    with pytest.raises(InstagramOAuthAdapterError):
        await InstagramCredentialUpgradeProvider(config(), client).upgrade(
            "synthetic-short", subject="111", resource="222", issuer="test-app-id"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["zero", "photos", "reel_after_ten"])
async def test_activation_never_requests_content(content: str) -> None:
    # The HTTP client has content ready if activation regresses to fetching it.
    media: dict[str, object] = (
        {"data": []}
        if content == "zero"
        else {
            "data": [{"id": str(i), "media_type": "IMAGE"} for i in range(10)],
            **(
                {"paging": {"cursors": {"after": "later-reel"}}}
                if content == "reel_after_ten"
                else {}
            ),
        }
    )
    client = FakeInstagramHttpClient([TOKEN, PROFILE, media, MEDIA, INSIGHTS])
    result = await InstagramCredentialUpgradeProvider(config(), client).upgrade(
        "synthetic-short", subject="111", resource="222", issuer="test-app-id"
    )
    assert result.expires_in == TOKEN["expires_in"]
    assert len(client.requests) == 2


@pytest.mark.asyncio
async def test_real_import_maps_only_current_observations() -> None:
    media: dict[str, object] = {
        "data": [
            {
                "id": "444",
                "media_product_type": "REELS",
                "media_type": "VIDEO",
                "timestamp": "2026-01-01T00:00:00Z",
            }
        ]
    }
    client = FakeInstagramHttpClient([media, INSIGHTS])
    page = await InstagramRecentImportProvider(config(), client).list_content_page(
        "synthetic-long", "222", cursor=None, page_size=5
    )
    assert len(page.items) == 1
    assert page.items[0].current_metrics
    assert all(item.observed_at.tzinfo is not None for item in page.items[0].current_metrics)
    assert is_eligible_import_content(page.items[0])
    assert "current_insights" in page.items[0].raw_payload


@pytest.mark.asyncio
async def test_namespace_fence_precedes_http() -> None:
    client = FakeInstagramHttpClient([])
    with pytest.raises(InstagramOAuthAdapterError):
        await InstagramCredentialUpgradeProvider(config(), client).upgrade(
            "synthetic-short", subject="111", resource="222", issuer="another-app"
        )
    assert not client.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", [{"permissions": []}, {"scope": ""}, {"permissions": [" "]}])
async def test_login_explicit_empty_grants_are_not_absent_evidence(
    evidence: dict[str, object],
) -> None:
    client = FakeInstagramHttpClient(
        [
            {"access_token": "synthetic-short", "user_id": "111", **evidence},
            PROFILE,
        ]
    )
    with pytest.raises(InstagramOAuthAdapterError, match="missing_profile_permission"):
        await InstagramCredentialUpgradeProvider(config(), client).exchange_login_code(
            "synthetic-code", "https://app.test/callback"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 403, 200])
@pytest.mark.parametrize("code", [10, 190, 200])
async def test_graph_insights_denial_preserves_metadata_but_invalid_token_fails(
    status: int,
    code: int,
) -> None:
    import httpx

    from app.infrastructure.platforms.instagram.oauth import HttpxInstagramHttpClient

    responses = [
        httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "444",
                        "media_product_type": "REELS",
                        "media_type": "VIDEO",
                        "timestamp": "2026-01-01T00:00:00Z",
                    }
                ]
            },
        ),
        httpx.Response(status, json={"error": {"code": code, "message": "private-operand"}}),
    ]
    client = HttpxInstagramHttpClient(
        timeout_seconds=1,
        transport=httpx.MockTransport(lambda _: responses.pop(0)),
    )
    provider = InstagramRecentImportProvider(config(), client)
    if code == 190:
        with pytest.raises(InstagramOAuthAdapterError, match="invalid_token") as error:
            await provider.list_content_page("synthetic-long", "222", cursor=None, page_size=5)
        assert "private-operand" not in str(error.value)
    else:
        page = await provider.list_content_page("synthetic-long", "222", cursor=None, page_size=5)
        assert len(page.items) == 1
        assert page.items[0].metrics_error == "insights_authorization_failure"
        assert page.items[0].current_metrics == ()
        assert "private-operand" not in str(page.items[0].raw_payload)
