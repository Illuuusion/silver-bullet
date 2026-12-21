"""Offline policy, parser, project budget, bounded retries and cache contracts."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app.infrastructure.youtube_trends import (
    CollectionStopped,
    YouTubeTrendProvider,
    next_reset,
    parse_video,
    thumbnail,
)
from app.trends.contracts import Language, TrendItem
from app.trends.service import TrendDiscoveryService, growth, original_link
from youtube_fixtures import transport, video

NOW = datetime(2026, 11, 6, 12, tzinfo=UTC)


class MemoryStore:
    def __init__(self) -> None:
        self.catalog: dict[str, TrendItem] = {}
        self.requests: dict[str, tuple[datetime, dict[str, Any] | None]] = {}
        self.usage: dict[tuple[str, str], int] = {}
        self.status: dict[str, Any] = {"status": "empty"}

    async def items(self, now: datetime) -> tuple[TrendItem, ...]:
        return tuple(item for item in self.catalog.values() if item.rights.expires_at > now)

    async def put(
        self,
        items: tuple[TrendItem, ...],
        missing: tuple[str, ...],
        observed_at: datetime | None = None,
    ) -> None:
        for identity in missing:
            self.catalog.pop(identity, None)
        for item in items:
            self.catalog[item.source_id] = item

    async def purge(self, now: datetime) -> None:
        self.catalog = {
            key: item for key, item in self.catalog.items() if item.rights.expires_at > now
        }
        self.requests = {key: value for key, value in self.requests.items() if value[0] > now}

    async def state(self) -> dict[str, Any]:
        return self.status.copy()

    async def set_state(
        self,
        status: str,
        *,
        retry_at: datetime | None = None,
        success: datetime | None = None,
    ) -> None:
        self.status.update(status=status, retry_at=retry_at)
        if success:
            self.status["last_success_at"] = success

    async def claim(self, key: str, now: datetime, expires: datetime) -> bool:
        if key in self.requests and self.requests[key][0] > now:
            return False
        self.requests[key] = (expires, None)
        return True

    async def response(self, key: str, now: datetime) -> dict[str, Any] | None:
        return (
            self.requests[key][1] if key in self.requests and self.requests[key][0] > now else None
        )

    async def complete(self, key: str, response: dict[str, Any]) -> None:
        self.requests[key] = (self.requests[key][0], response)

    async def reserve(self, bucket: str, now: datetime, limit: int) -> bool:
        key = (next_reset(now).isoformat(), bucket)
        if self.usage.get(key, 0) >= limit:
            return False
        self.usage[key] = self.usage.get(key, 0) + 1
        return True


def test_parser_optional_metrics_duration_availability_and_provenance() -> None:
    raw = video(0, NOW)
    item = parse_video(raw, NOW, ("study",))
    assert item and item.platform == "youtube" and item.metrics[0].observations[0].value == 0
    assert item.duration_seconds == 30 and not item.rights.creative_summary
    assert item.api_version == "youtube-data-v3" and item.metric_definition
    assert growth(item, NOW) is None
    unavailable = parse_video(video(2, NOW), NOW, ("work",))
    assert unavailable is not None and unavailable.metrics == ()
    for duration, valid in (
        ("PT3M59S", True),
        ("PT4M", False),
        ("PT1H", False),
        ("PT0S", False),
        ("P1D", False),
        ("invalid", False),
    ):
        candidate = deepcopy(raw)
        candidate["contentDetails"]["duration"] = duration
        assert bool(parse_video(candidate, NOW, ())) == valid
    for field, value in (("privacyStatus", "private"), ("uploadStatus", "deleted")):
        candidate = deepcopy(raw)
        candidate["status"][field] = value
        assert parse_video(candidate, NOW, ()) is None
    for malformed in ({}, {**raw, "snippet": None}, {**raw, "id": "bad"}):
        assert parse_video(malformed, NOW, ()) is None
    assert original_link("https://www.youtube.com/watch?v=SBdemo00000", "youtube")
    assert not original_link("https://www.youtube.com/watch?v=SBdemo00000&key=secret", "youtube")
    assert not thumbnail(
        "https://i.ytimg.com.evil.test/vi/SBdemo00000/hqdefault.jpg", "SBdemo00000"
    )


@pytest.mark.asyncio
async def test_mock_collection_cache_dedup_unavailable_and_source_sorting() -> None:
    store = MemoryStore()
    calls: list[httpx.Request] = []
    provider = YouTubeTrendProvider(store, synthetic=True, transport=transport(NOW, calls))
    assert await provider.collect(NOW) == "ready"
    assert len(calls) == 20 and len(store.catalog) == 10
    assert await provider.collect(NOW + timedelta(minutes=1)) == "ready"
    assert len(calls) == 20
    service = TrendDiscoveryService(provider)
    feed: Any = await service.feed(NOW, source="youtube", youtube_consent=True, days=7)
    assert len(feed["items"]) == 10 and not feed["modes"]["rising"]
    assert all(
        row["growth_per_hour"] is None and row["platform"] == "youtube" for row in feed["items"]
    )
    assert (await service.feed(NOW, source="instagram"))["items"] == []
    assert (await service.feed(NOW, source="youtube"))["items"] == []
    assert (await service.feed(NOW, source="youtube", youtube_consent=True, mode="rising"))[
        "items"
    ] == []
    assert (await service.feed(NOW, source="youtube", youtube_consent=True, tag="Career"))["items"]
    assert len(calls) == 20  # Reads never invoke the injected transport.
    # Disappeared/private IDs are physically removed on the next details refresh.
    provider.transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"items": []}))
    await provider.details(("SBdemo00000",), {}, NOW + timedelta(hours=2))
    assert "SBdemo00000" not in store.catalog
    await store.purge(NOW + timedelta(days=1))
    assert not store.catalog and not store.requests


@pytest.mark.asyncio
async def test_shared_budget_charges_retries_and_never_spends_reserve() -> None:
    store = MemoryStore()
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(503, json={})

    provider = YouTubeTrendProvider(store, synthetic=True, transport=httpx.MockTransport(handle))
    with pytest.raises(CollectionStopped, match="unavailable"):
        await provider.request("search", {"q": "first"}, NOW, 6)
    assert len(calls) == 2 and sum(store.usage.values()) == 2
    store.status = {"status": "ready"}
    key = (next_reset(NOW).isoformat(), "search")
    store.usage[key] = 39
    with pytest.raises(CollectionStopped, match="quota_exceeded"):
        await provider.request("search", {"q": "second"}, NOW, 6)
    assert store.usage[key] == 40 and len(calls) == 3
    with pytest.raises(CollectionStopped):
        await provider.request("search", {"q": "third"}, NOW, 6)
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_quota_exceeded_cooldown_and_configuration_fail_closed() -> None:
    store = MemoryStore()
    calls: list[httpx.Request] = []

    def exhausted(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(403, json={"error": {"errors": [{"reason": "quotaExceeded"}]}})

    provider = YouTubeTrendProvider(store, synthetic=True, transport=httpx.MockTransport(exhausted))
    assert await provider.collect(NOW) == "quota_exceeded"
    assert await provider.collect(NOW + timedelta(hours=1), profiles=(1,)) == "quota_exceeded"
    assert len(calls) == 1 and store.status["retry_at"] == next_reset(NOW)
    configs: tuple[dict[str, Any], ...] = (
        {},
        {"enabled": True},
        {"enabled": True, "policy_ready": True},
        {"api_key": "test"},
    )
    for config in configs:
        disabled = YouTubeTrendProvider(store, transport=httpx.MockTransport(exhausted), **config)
        assert not await disabled.discover(NOW) and await disabled.collect(NOW) != "ready"
    assert len(calls) == 1
    # PT DST transitions are calendar resets, not a hard-coded UTC offset.
    assert next_reset(datetime(2026, 3, 8, 9, tzinfo=UTC)).hour == 7
    assert next_reset(datetime(2026, 11, 1, 8, tzinfo=UTC)).hour == 8


@pytest.mark.asyncio
async def test_concurrent_identical_requests_one_winner_and_authored_note_only() -> None:
    store = MemoryStore()
    calls: list[httpx.Request] = []
    provider = YouTubeTrendProvider(store, synthetic=True, transport=transport(NOW, calls))
    await asyncio.gather(provider.collect(NOW, profiles=(0,)), provider.collect(NOW, profiles=(0,)))
    assert len([call for call in calls if call.url.path.endswith("/search")]) == 1
    notes: list[str] = []

    class Workspace:
        async def save(self, note: str, language: Language) -> dict[str, object]:
            notes.append(note)
            return {"note": note}

    item = next(iter(store.catalog.values()))
    service = TrendDiscoveryService(provider)
    with pytest.raises(ValueError):
        await service.save_idea(item.id, "ru", NOW, Workspace())
    await service.save_idea(item.id, "ru", NOW, Workspace(), youtube_consent=True)
    assert "Учёба" in notes[0]
    assert all(
        value not in notes[0]
        for value in (item.title.ru, item.channel_title or "Synthetic", item.id, "http")
    )


@pytest.mark.asyncio
async def test_pagination_cross_page_dedup_and_invalid_search_ids() -> None:
    store = MemoryStore()
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/search"):
            second = request.url.params.get("pageToken") == "second"
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": {"videoId": "SBdemo00000"}},
                        {"id": {"videoId": None}},
                        {"id": {"videoId": "invalid"}},
                        {"id": {"videoId": "SBdemo00000"}},
                    ],
                    **({} if second else {"nextPageToken": "second"}),
                },
            )
        return httpx.Response(200, json={"items": [video(0, NOW)]})

    provider = YouTubeTrendProvider(store, synthetic=True, transport=httpx.MockTransport(handle))
    assert await provider.collect(NOW, profiles=(0,), max_pages=2) == "ready"
    assert len(store.catalog) == 1
    assert len([request for request in calls if request.url.path.endswith("/search")]) == 2
    assert len([request for request in calls if request.url.path.endswith("/videos")]) == 1
    assert sum(store.usage.values()) == 3


@pytest.mark.asyncio
async def test_key_is_header_only_and_provider_errors_are_sanitized(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = MemoryStore()
    marker = "synthetic-secret-marker"

    def handle(request: httpx.Request) -> httpx.Response:
        assert marker not in str(request.url)
        assert request.headers["X-Goog-Api-Key"] == marker
        return httpx.Response(403, json={"error": {"message": marker}})

    provider = YouTubeTrendProvider(
        store,
        enabled=True,
        policy_ready=True,
        api_key=marker,
        transport=httpx.MockTransport(handle),
    )
    assert await provider.collect(NOW, profiles=(0,)) == "unavailable"
    assert marker not in caplog.text and marker not in str(await store.state())


@pytest.mark.asyncio
async def test_default_runtime_has_no_fictional_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import get_settings
    from app.infrastructure.trend_providers import discovery_service

    monkeypatch.setenv("APP_YOUTUBE_TRENDS_ENABLED", "false")
    monkeypatch.setenv("APP_YOUTUBE_TRENDS_POLICY_READY", "false")
    get_settings.cache_clear()
    try:
        feed: Any = await discovery_service().feed(NOW, youtube_consent=True)
        assert not feed["items"]
        assert all(provider["status"] == "disabled" for provider in feed["providers"])
        assert not any(provider["synthetic"] for provider in feed["providers"])
    finally:
        get_settings.cache_clear()
