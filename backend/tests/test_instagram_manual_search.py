"""Offline commands: real credential guards and existing Graph adapter, MockTransport only."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest

from app.infrastructure.instagram_fresh import collect
from app.infrastructure.instagram_hashtag_trends import InstagramHashtagTrendProvider, ProbeStopped
from app.infrastructure.instagram_manual_search import ManualInstagramSearch
from app.infrastructure.instagram_service_auth import (
    FacebookServiceAuth,
    ServiceAuthError,
    inspect_token,
)
from app.trends.hashtag import HashtagSearch
from test_instagram_fresh import Store, Vault, config, debug
from test_instagram_hashtag_trends import NOW, OWNER


class ManualStore(Store):
    busy = False

    @asynccontextmanager
    async def service_operation(self, namespace: str) -> AsyncGenerator[bool]:
        yield not self.busy

    async def reserve_refresh(self, account: str, tag: str, now: Any) -> str:
        return "reserved"

    async def purge_fresh(self, now: Any, namespace: str, *, revoke: bool = False) -> None:
        for key, (value, expires) in list(self.cache_data.items()):
            if value.get("catalog_namespace") == namespace and (revoke or expires <= now):
                self.cache_data.pop(key)


async def setup(
    response: dict[str, Any], *, code: int = 200
) -> tuple[ManualInstagramSearch, list[httpx.Request], Vault]:
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.url.path.endswith(("ig_hashtag_search", "recent_media"))
        if request.url.path.endswith("ig_hashtag_search"):
            return httpx.Response(200, json={"data": [{"id": "123456"}]})
        return httpx.Response(code, json=response)

    settings = config()
    settings.manual_search_enabled = True
    settings.manual_search_user_ids = frozenset({OWNER})
    store, vault = ManualStore(), Vault()
    ref = await vault.store("synthetic-server-token")
    await store.cache(
        "service:" + settings.namespace,
        {**inspect_token(debug(), settings.app_id, NOW), "vault_reference": ref},
        NOW + timedelta(days=60),
    )
    adapter = InstagramHashtagTrendProvider(
        store, synthetic=True, transport=httpx.MockTransport(handle), service_config=settings
    )
    auth = FacebookServiceAuth(settings, store, vault, transport=httpx.MockTransport(handle))
    return ManualInstagramSearch(settings, store, adapter, auth), calls, vault


def body(tag: str = "#STUDY") -> HashtagSearch:
    return HashtagSearch(hashtag=tag, confirm=True)


@pytest.mark.asyncio
async def test_explicit_recent_only_max20_dedup_caption_and_no_secret_or_media_url() -> None:
    rows: list[dict[str, Any]] = [
        {
            "id": str(i + 1),
            "media_type": "VIDEO",
            "caption": "Source caption",
            "permalink": f"https://www.instagram.com/p/SBtest{i}/",
            "like_count": 0,
            "timestamp": NOW.isoformat(),
            "media_url": "https://example.com/never-download.mp4",
        }
        for i in range(25)
    ]
    rows.insert(1, rows[0])
    rows.insert(2, {"id": "999", "media_type": "IMAGE"})
    rows.insert(3, {"id": "888"})
    service, calls, vault = await setup({"data": rows, "paging": {"next": "NEVER_FOLLOW"}})
    assert (await service.status(OWNER, NOW))["can_search"] and not calls
    result = await service.search(OWNER, body(), NOW)
    assert result["status"] == "ok" and 0 < len(result["items"]) <= 20
    assert len({item["id"] for item in result["items"]}) == len(result["items"])
    assert all(item["type"] == "video" and not item["reel_confirmed"] for item in result["items"])
    item = result["items"][0]
    assert item["caption"] == "Source caption" and item["cover"] is None
    assert item["like_count"] == 0 and item["comments_count"] is None
    assert calls[-1].url.params["limit"] == "20" and "caption" in calls[-1].url.params["fields"]
    assert "media_url" not in calls[-1].url.params["fields"]
    assert [req.url.path.rsplit("/", 1)[-1] for req in calls] == [
        "ig_hashtag_search",
        "recent_media",
    ]
    assert not any(secret in str(result) for secret in vault.secrets.values())
    assert "vault_reference" not in str(result) and "never-download" not in str(result)
    cached = await service.search(OWNER, body(), NOW + timedelta(minutes=1))
    assert cached["items"] == result["items"] and cached["cache_hit"] and len(calls) == 2
    await service.search(OWNER, body(), NOW + timedelta(minutes=16))
    assert len(calls) == 3  # ID cache retained; one recent_media after results expire.


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", ["policy", "user", "manual", "readonly", "stale", "vault", "busy"])
async def test_access_fails_closed_and_hides_existing_cache(gate: str) -> None:
    service, calls, vault = await setup({"data": []})
    user = OWNER
    at = NOW
    expected = ""
    if gate == "policy":
        service.config.policy_approved = False
        service.config.owner_test_enabled = True
        expected = "public_content_disabled"
    elif gate == "user":
        user, expected = uuid4(), "team_only"
    elif gate == "manual":
        service.config.manual_search_enabled, expected = False, "manual_search_disabled"
    elif gate == "readonly":
        service.read_only, expected = True, "read_only"
    elif gate == "stale":
        at, expected = NOW + timedelta(hours=25), "reconnect_required"
    elif gate == "vault":
        vault.secrets.clear()
        expected = "vault_unavailable"
    else:
        service.store.busy = True  # type: ignore[attr-defined]
        expected = "operation_in_progress"
    result = await service.search(user, body(), at)
    assert result["status"] == expected and result["items"] == [] and not calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response,http,status",
    [
        ({"data": []}, 200, "empty"),
        ({"error": {"code": 10, "message": "synthetic-server-token"}}, 400, "permissions_denied"),
        ({"error": {"code": 4}}, 400, "meta_rate_limit"),
        ({"error": {"code": 190, "error_subcode": 458}}, 400, "access_revoked"),
        ({"error": {"code": 100}}, 429, "meta_rate_limit"),
        ({"error": {"code": 10}}, 503, "meta_unavailable"),
    ],
)
async def test_empty_permissions_rate_limits_no_retries(
    response: dict[str, Any], http: int, status: str
) -> None:
    service, calls, _ = await setup(response, code=http)
    result = await service.search(OWNER, body(), NOW)
    assert result["status"] == status and result["items"] == [] and len(calls) == 2
    assert "synthetic-server-token" not in str(result)
    await service.search(OWNER, body(), NOW + timedelta(seconds=1))
    assert len(calls) == 2


async def operator_setup() -> tuple[ManualInstagramSearch, list[httpx.Request], Vault]:
    service, calls, vault = await setup({"data": [{"id": "1", "media_type": "VIDEO"}]})
    settings = service.config
    settings.policy_approved = False
    settings.manual_search_enabled = False
    settings.manual_search_user_ids = frozenset()
    settings.owner_test_enabled = True
    settings.meta_app_role_confirmed = True
    settings.meta_development_access_confirmed = True
    settings.owner_test_terms_approved = True
    settings.operator_search_enabled = True
    settings.operator_search_user_ids = frozenset({OWNER})
    # Exercise live authorization guards with a mandatory offline transport.
    service.adapter.synthetic = False
    service.feed.synthetic = False
    return service, calls, vault


@pytest.mark.asyncio
async def test_operator_search_without_global_policy_and_no_implicit_collection() -> None:
    service, calls, _ = await operator_setup()
    assert not service.config.collection_allowed
    assert (await service.status(OWNER, NOW))["can_search"] and not calls
    result = await service.search(OWNER, body(), NOW)
    assert result["status"] == "ok" and len(result["items"]) == 1
    assert not result["synthetic"] and len(calls) == 2
    assert (await service.search(OWNER, body(), NOW))["cache_hit"] and len(calls) == 2
    assert (await service.search(uuid4(), body(), NOW))["status"] == "operator_only"
    with pytest.raises(ProbeStopped, match="public_content_disabled"):
        service.adapter.guard_collection()
    assert service.auth is not None
    with pytest.raises(ServiceAuthError, match="public_content_disabled"):
        await service.auth.cached_token(NOW)
    with pytest.raises(ProbeStopped, match="public_content_disabled"):
        await collect(
            service.feed,
            service.adapter,
            await service.auth.cached_token(NOW, manual_user=OWNER),
            service.config.ig_user_id,
            "v25.0",
            "study",
            NOW,
        )
    # Even the explicit operator context cannot call top_media.
    async with httpx.AsyncClient(transport=service.adapter.transport) as client:
        with pytest.raises(ProbeStopped, match="public_content_disabled"):
            await service.adapter.get(client, "123/top_media", {}, {}, manual_user=OWNER)
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag",
    [
        "enabled",
        "owner_approved",
        "owner_test_enabled",
        "meta_app_role_confirmed",
        "meta_development_access_confirmed",
        "owner_test_terms_approved",
        "operator_search_enabled",
    ],
)
async def test_operator_each_attestation_is_required_even_with_cached_results(flag: str) -> None:
    service, calls, _ = await operator_setup()
    assert (await service.search(OWNER, body(), NOW))["items"]
    setattr(service.config, flag, False)
    result = await service.search(OWNER, body(), NOW)
    assert not result["items"] and not result["can_search"] and len(calls) == 2


@pytest.mark.asyncio
async def test_operator_allowlist_and_token_freshness_cannot_be_inferred_from_login() -> None:
    service, calls, _ = await operator_setup()
    service.config.operator_search_user_ids = frozenset()
    service.config.manual_search_enabled = True
    service.config.manual_search_user_ids = frozenset({OWNER})
    assert not (await service.status(OWNER, NOW))["can_search"]
    service.config.operator_search_user_ids = frozenset({OWNER})
    assert not (await service.status(OWNER, NOW + timedelta(hours=25)))["can_search"]
    assert not calls


@pytest.mark.asyncio
async def test_confirmed_tester_requires_explicit_uuid_and_revocation_hides_shared_cache() -> None:
    service, calls, _ = await operator_setup()
    tester, other = uuid4(), uuid4()
    assert (await service.search(tester, body(), NOW))["status"] == "operator_only"
    assert not calls
    # The operator records the accepted service-app role/use-case evidence out of band.
    # No Login role, shared team membership or global approval adds a UUID here.
    service.config.operator_search_user_ids = frozenset({OWNER, tester})
    assert (await service.search(OWNER, body(), NOW))["items"]
    admitted = await service.search(tester, body(), NOW)
    assert admitted["items"] and admitted["cache_hit"] and len(calls) == 2
    assert not service.config.collection_allowed and not service.config.manual_search_enabled
    denied = await service.search(other, body(), NOW)
    assert denied["status"] == "operator_only" and not denied["items"]
    service.config.operator_search_user_ids = frozenset({OWNER})
    denied = await service.search(tester, body(), NOW)
    assert not denied["can_search"] and not denied["items"] and len(calls) == 2
    assert (await service.search(OWNER, body(), NOW))["cache_hit"]
