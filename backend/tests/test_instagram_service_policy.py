"""Scoped owner OAuth cannot authorize any public-content entry point. Offline only."""

import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.infrastructure.instagram_fresh import collect
from app.infrastructure.instagram_hashtag_trends import InstagramHashtagTrendProvider, ProbeStopped
from app.infrastructure.instagram_service_auth import ServiceSettings
from app.trends.fresh import FreshFeed
from test_instagram_fresh import Store, config
from test_instagram_hashtag_trends import NOW, OWNER, request
from test_instagram_service_operator import allow_owner_test


def owner_test_config() -> ServiceSettings:
    settings = config()
    allow_owner_test(settings)
    return settings


@pytest.mark.asyncio
async def test_direct_refresh_refuses_before_cache_reservation_or_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = Store()
    settings = owner_test_config()
    feed = FreshFeed(store, settings.namespace)
    await store.cache(
        feed.key("study"), {"fetched_at": NOW.isoformat()}, NOW + timedelta(hours=1)
    )
    original = dict(store.cache_data)
    adapter = InstagramHashtagTrendProvider(store, service_config=settings)

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Unapproved refresh touched cache, budget or HTTP")

    monkeypatch.setattr(store, "cached", forbidden)
    monkeypatch.setattr(store, "reserve_refresh", forbidden)
    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    with pytest.raises(ProbeStopped, match="public_content_disabled"):
        await collect(feed, adapter, SecretStr("synthetic-token"), "123", "v25.0", "study", NOW)
    assert store.cache_data == original


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["99/recent_media", "99/top_media", "ig_hashtag_search"])
async def test_public_http_boundary_refuses_owner_oauth_authority(path: str) -> None:
    store = Store()
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"data": []})

    adapter = InstagramHashtagTrendProvider(store, service_config=owner_test_config())
    diagnostic: dict[str, Any] = {"requests_sent": 0, "request_diagnostics": []}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ProbeStopped, match="public_content_disabled"):
            await adapter.get(client, path, {}, diagnostic)
    assert not calls and not store.cache_data and diagnostic["requests_sent"] == 0


@pytest.mark.asyncio
async def test_legacy_api_probe_cannot_bypass_public_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = Store()
    provider = InstagramHashtagTrendProvider(
        store, owner_id=OWNER, enabled=True, service_config=owner_test_config()
    )
    # Even a ready legacy credential cannot authorize a public request.
    monkeypatch.setattr(provider, "status", lambda: {"status": "ready_for_probe"})
    result = await provider.search(OWNER, request(), NOW)
    assert result["status"] == "public_content_disabled"
    assert not store.cache_data


@pytest.mark.parametrize("field", ["policy_approved", "enabled", "owner_approved"])
def test_collection_requires_each_original_guard(field: str) -> None:
    settings = config()
    settings.owner_test_enabled = True
    settings.meta_app_role_confirmed = True
    settings.meta_development_access_confirmed = True
    settings.owner_test_terms_approved = True
    setattr(settings, field, False)
    adapter = InstagramHashtagTrendProvider(Store(), service_config=settings)
    with pytest.raises(ProbeStopped, match="public_content_disabled"):
        adapter.guard_collection()


def test_synthetic_collection_cannot_select_network_transport() -> None:
    with pytest.raises(ValueError, match="MockTransport"):
        InstagramHashtagTrendProvider(Store(), synthetic=True, transport=httpx.AsyncHTTPTransport())


@pytest.mark.parametrize("scheduled", [False, True])
def test_actual_cli_refresh_refuses_owner_test_before_any_io(
    tmp_path: Path, scheduled: bool
) -> None:
    settings = owner_test_config()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "APP_DATABASE_URL": "postgresql+asyncpg://unused@127.0.0.1:1/never_connect",
        "SB_IG_SERVICE_APP_ID": settings.app_id,
        "SB_IG_SERVICE_PAGE_ID": settings.page_id,
        "SB_IG_SERVICE_IG_USER_ID": settings.ig_user_id,
        "SB_IG_SERVICE_APP_SECRET": "synthetic-secret-never-live",
    }
    for name in (
        "enabled", "owner_approved", "policy_approved", "owner_test_enabled",
        "meta_app_role_confirmed", "meta_development_access_confirmed",
        "owner_test_terms_approved",
    ):
        env["SB_IG_SERVICE_" + name.upper()] = str(getattr(settings, name)).lower()
    env["SB_IG_SERVICE_SCHEDULE_ENABLED"] = "true"
    command = [sys.executable, "-m", "app.operations.instagram_fresh", "refresh"]
    if scheduled:
        command.append("--scheduled")
    result = subprocess.run(
        command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10, check=False
    )
    assert result.returncode == 1 and result.stdout == ""
    assert result.stderr.strip() == "Служебный Instagram: public_content_disabled"
    assert "synthetic-secret" not in result.stderr
