"""Offline catalog and service-token lifecycle; no real Meta requests."""

from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import SecretStr

from app.infrastructure.instagram_fresh import collect
from app.infrastructure.instagram_hashtag_trends import InstagramHashtagTrendProvider
from app.infrastructure.instagram_service_auth import (
    FacebookServiceAuth,
    ServiceAuthError,
    ServiceSettings,
    inspect_token,
)
from app.trends.fresh import TOPICS, FreshFeed
from instagram_fresh_fixtures import transport
from test_instagram_hashtag_trends import NOW, MemoryStore


class Store(MemoryStore):
    async def consume(self, key: str, now: Any) -> dict[str, Any] | None:
        value = await self.cached(key, now)
        self.cache_data.pop(key, None)
        return value

    async def reserve_refresh(self, account: str, tag: str, now: Any) -> str:
        return await self.reserve(account, tag, now)


class Vault:
    def __init__(self) -> None:
        self.secrets: dict[str, str] = {}

    async def store(self, secret: str) -> str:
        ref = str(len(self.secrets) + 1)
        self.secrets[ref] = secret
        return ref

    async def retrieve(self, reference: str) -> str | None:
        return self.secrets.get(reference)

    async def delete(self, reference: str) -> None:
        self.secrets.pop(reference, None)


def config() -> ServiceSettings:
    return ServiceSettings(
        enabled=True,
        app_id="10001",
        page_id="10002",
        ig_user_id="10003",
        policy_approved=True,
        owner_approved=True,
        app_secret=SecretStr("offline-app-secret"),
    )


def debug(**updates: Any) -> dict[str, Any]:
    return {
        "app_id": config().app_id,
        "type": "USER",
        "is_valid": True,
        "user_id": "123456",
        "scopes": ["instagram_basic", "pages_read_engagement", "pages_show_list"],
        "expires_at": int((NOW + timedelta(days=60)).timestamp()),
        "data_access_expires_at": int((NOW + timedelta(days=90)).timestamp()),
        **updates,
    }


@pytest.mark.asyncio
async def test_recent_only_cache_filters_dedup_no_pagination_and_expiry() -> None:
    calls: list[httpx.Request] = []
    store = Store()
    feed = FreshFeed(store, "test", synthetic=True)
    adapter = InstagramHashtagTrendProvider(store, synthetic=True, transport=transport(NOW, calls))
    assert (await feed.read(NOW))["items"] == [] and calls == []
    assert await collect(feed, adapter, SecretStr("fixture"), "123", "v25.0", "#STUDY", NOW) == "ok"
    assert [r.url.path.rsplit("/", 1)[-1] for r in calls] == ["ig_hashtag_search", "recent_media"]
    assert calls[-1].url.params["limit"] == "50"
    assert (
        await collect(feed, adapter, SecretStr("fixture"), "123", "v25.0", "study", NOW) == "cached"
    )
    for category in TOPICS:
        await feed.read(NOW, category)
    page = await feed.read(NOW)
    assert len(page["items"]) == 2 and len(calls) == 2
    assert page["items"][0]["like_count"] == 42 and page["items"][0]["comments_count"] == 0
    assert page["items"][1]["like_count"] is None and page["items"][1]["cover"] is None
    assert "caption" not in page["items"][0] and not page["items"][0]["reel_confirmed"]
    assert (await feed.read(NOW, tag="#STUDY"))["items"] == page["items"]
    assert (await FreshFeed(store, "test").read(NOW))["items"] == []
    assert (await feed.read(NOW + timedelta(hours=24)))["items"] == []
    with pytest.raises(ValueError):
        await feed.read(NOW, tag="bad/tag")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,status", [(190, "reconnect_required"), (10, "permissions_denied"), (4, "meta_rate_limit")]
)
async def test_catalog_errors_no_retries(code: int, status: str) -> None:
    calls: list[httpx.Request] = []

    def handle(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(
            400, json={"error": {"code": code, "message": "secret-fixture-should-not-persist"}}
        )

    store = Store()
    feed = FreshFeed(store, "test", synthetic=True)
    adapter = InstagramHashtagTrendProvider(
        store, synthetic=True, transport=httpx.MockTransport(handle)
    )
    assert (
        await collect(feed, adapter, SecretStr("secret-fixture"), "123", "v25.0", "study", NOW)
        == status
    )
    assert len(calls) == 1 and "secret-fixture" not in str(store.cache_data)
    # Cooldown preserves the failure instead of reporting a successful cache hit.
    assert (
        await collect(feed, adapter, SecretStr("secret-fixture"), "123", "v25.0", "study", NOW)
        == status
    )
    assert len(calls) == 1


@pytest.mark.parametrize(
    "changes,error",
    [
        ({"app_id": "wrong"}, "wrong_app_id"),
        ({"scopes": []}, "permissions_denied"),
        ({"type": "PAGE"}, "reconnect_required"),
        ({"type": "SYSTEM_USER"}, "reconnect_required"),
        ({"is_valid": False}, "reconnect_required"),
        ({"expires_at": 0}, "reconnect_required"),
        ({"data_access_expires_at": int(NOW.timestamp()) - 1}, "token_expired"),
    ],
)
def test_token_fails_closed(changes: dict[str, Any], error: str) -> None:
    with pytest.raises(ServiceAuthError, match=error):
        inspect_token(debug(**changes), config().app_id, NOW)


def test_warning_and_data_access_deadline() -> None:
    result = inspect_token(
        debug(data_access_expires_at=int((NOW + timedelta(days=2)).timestamp())),
        config().app_id,
        NOW,
    )
    assert result["warning"] and result["expires_at"] == (NOW + timedelta(days=2)).isoformat()
    assert not inspect_token(debug(), config().app_id, NOW)["warning"]


@pytest.mark.asyncio
async def test_consent_server_exchange_validation_vault_reconnect_and_single_use_state() -> None:
    calls: list[httpx.Request] = []
    revoked = False

    def handle(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if req.url.path.endswith("debug_token"):
            return httpx.Response(
                200,
                json={
                    "data": debug(
                        is_valid=not revoked,
                        **({"error": {"code": 190, "error_subcode": 458}} if revoked else {}),
                    )
                },
            )
        if req.url.path.endswith(config().page_id):
            return httpx.Response(
                200,
                json={
                    "id": config().page_id,
                    "instagram_business_account": {"id": config().ig_user_id},
                },
            )
        return httpx.Response(200, json={"access_token": "offline-token", "expires_in": 5184000})

    store, vault = Store(), Vault()
    auth = FacebookServiceAuth(config(), store, vault, transport=httpx.MockTransport(handle))
    url = await auth.start(NOW)
    assert "secret" not in url and "token" not in url
    state = parse_qs(urlsplit(url).query)["state"][0]
    with pytest.raises(ServiceAuthError, match="invalid_state"):
        await auth.connect("wrong-state", SecretStr("code"), NOW)
    await auth.connect(state, SecretStr("code"), NOW)
    assert len(calls) == 6 and "offline-token" not in str(store.cache_data)
    assert "fb_exchange_token" in calls[3].url.params
    with pytest.raises(ServiceAuthError, match="invalid_state"):
        await auth.connect(state, SecretStr("code"), NOW)
    assert (await auth.check(NOW)).get_secret_value() == "offline-token"
    revoked = True
    with pytest.raises(ServiceAuthError, match="access_revoked"):
        await auth.check(NOW)
    assert not vault.secrets
    saved = await store.cached(auth.key, NOW)
    assert saved and saved["state"] == "reconnect_required"
    assert len(calls) == 9


@pytest.mark.asyncio
async def test_wrong_app_never_exchanges_or_activates() -> None:
    calls: list[httpx.Request] = []

    def handle(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(200, json={"access_token": "offline", "data": debug(app_id="wrong")})

    store, vault = Store(), Vault()
    auth = FacebookServiceAuth(config(), store, vault, transport=httpx.MockTransport(handle))
    state = parse_qs(urlsplit(await auth.start(NOW)).query)["state"][0]
    with pytest.raises(ServiceAuthError, match="wrong_app_id"):
        await auth.connect(state, SecretStr("code"), NOW)
    assert len(calls) == 2 and not vault.secrets
    assert await store.cached(auth.key, NOW) is None


@pytest.mark.asyncio
async def test_disabled_oauth_and_stale_health_hide_catalog() -> None:
    store = Store()
    auth = FacebookServiceAuth(ServiceSettings(), store, Vault())
    with pytest.raises(ServiceAuthError, match="disabled"):
        await auth.start(NOW)
    feed = FreshFeed(store, "live")
    await store.cache(
        "service:live",
        {
            "state": "active",
            "checked_at": (NOW - timedelta(days=2)).isoformat(),
            "expires_at": (NOW + timedelta(days=1)).isoformat(),
        },
        NOW + timedelta(days=10),
    )
    assert (await feed.read(NOW))["connection"] == "reconnect_required"


@pytest.mark.asyncio
async def test_empty_recent_snapshot_replaces_old_items_and_provenance_is_strict() -> None:
    store = Store()
    feed = FreshFeed(store, "test", synthetic=True)
    await store.cache(
        feed.key("study"),
        {
            "status": "ok",
            "fetched_at": (NOW - timedelta(hours=2)).isoformat(),
            "items": [{"id": "old", "type": "video"}],
        },
        NOW + timedelta(hours=1),
    )

    def handle(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"id": "123"}] if req.url.path.endswith("ig_hashtag_search") else []},
        )

    adapter = InstagramHashtagTrendProvider(
        store, synthetic=True, transport=httpx.MockTransport(handle)
    )
    assert (
        await collect(feed, adapter, SecretStr("fixture"), "123", "v25.0", "study", NOW) == "empty"
    )
    assert (await feed.read(NOW))["items"] == []
    with pytest.raises(ValueError, match="provenance"):
        await collect(
            FreshFeed(store, "live"), adapter, SecretStr("fixture"), "123", "v25.0", "study", NOW
        )


@pytest.mark.asyncio
async def test_missing_vault_secret_requires_reconnect_and_no_provider_call() -> None:
    store = Store()
    auth = FacebookServiceAuth(config(), store, Vault())
    await store.cache(
        auth.key, {"state": "active", "vault_reference": "missing"}, NOW + timedelta(days=1)
    )
    with pytest.raises(ServiceAuthError, match="vault_unavailable"):
        await auth.check(NOW)
    state = await store.cached(auth.key, NOW)
    assert state and state["state"] == "reconnect_required"
