"""Offline contracts only; none of these tests establish real Meta access."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from app.infrastructure.instagram_hashtag_trends import (
    FIELDS,
    InstagramHashtagTrendProvider,
    cover_url,
    credentials,
    publication,
    safe_error_message,
)
from app.trends.hashtag import HashtagSearch

NOW = datetime(2026, 11, 8, tzinfo=UTC)
OWNER = uuid4()


class MemoryStore:
    def __init__(self) -> None:
        self.cache_data: dict[str, tuple[dict[str, Any], datetime]] = {}
        self.spent = False

    async def cached(self, key: str, now: datetime) -> dict[str, Any] | None:
        value = self.cache_data.get(key)
        return value[0] if value and value[1] > now else None

    async def cache(self, key: str, value: dict[str, Any], expires: datetime) -> None:
        self.cache_data[key] = value, expires

    async def reserve(self, account: str, tag: str, now: datetime) -> str:
        if self.spent:
            return "probe_exhausted"
        self.spent = True
        return "reserved"


def request(tag: str = "#Study") -> HashtagSearch:
    return HashtagSearch(hashtag=tag, confirm=True)


def row() -> dict[str, Any]:
    return {
        "id": "12345",
        "media_type": "VIDEO",
        "media_product_type": "REELS",
        "timestamp": NOW.isoformat(),
        "caption": "Synthetic caption",
        "like_count": 0,
        "permalink": "https://www.instagram.com/reel/SBsynthetic/",
        "media_url": "https://scontent.cdninstagram.com/must-not-fetch.mp4",
    }


@pytest.mark.parametrize(
    "tag",
    ["", "##study", "one two", "a/b", "a.b", "x" * 31, "12345", "http://host", "📚", "a\x00b"],
)
def test_invalid_hashtag(tag: str) -> None:
    with pytest.raises(ValidationError):
        request(tag)


def test_normalize_and_confirm() -> None:
    assert request(" #УЧЁБА ").hashtag == "учёба"
    assert request("#Study_2026").hashtag == "study_2026"
    with pytest.raises(ValidationError):
        HashtagSearch.model_validate({"hashtag": "study", "confirm": False})
    with pytest.raises(ValidationError):
        HashtagSearch.model_validate({"hashtag": "study", "confirm": True, "token": "no"})


def test_optional_fields_links_covers_and_reels() -> None:
    item = publication(row(), NOW, "v25.0")
    assert item and item["type"] == "video" and item["reel_confirmed"] is False
    assert item["cover"] is None and item["like_count"] == 0 and item["comments_count"] is None
    assert "media_product_type" not in item["returned_fields"]
    minimal = publication({"id": "55"}, NOW, "v25.0")
    assert minimal and minimal["published_at"] is None and minimal["caption"] is None
    assert minimal["permalink"] is None and minimal["type"] == "unknown"
    assert publication({"id": "bad"}, NOW, "v25.0") is None
    unsafe = publication(
        {
            **row(),
            "permalink": "https://evil.invalid/",
            "like_count": True,
            "timestamp": "tomorrow",
        },
        NOW,
        "v25.0",
    )
    assert unsafe and unsafe["permalink"] is None and unsafe["like_count"] is None
    assert unsafe["published_at"] is None
    for url in (
        "https://localhost/a",
        "https://cdninstagram.com.evil.invalid/a",
        "https://scontent.cdninstagram.com/a?access_token=secret",
        "file:///tmp/a",
        "https://user:pass@scontent.cdninstagram.com/a",
    ):
        assert cover_url(url) is None
    assert cover_url("https://scontent.cdninstagram.com/image.jpg")


@pytest.mark.asyncio
async def test_three_gets_dedup_missing_fields_cache_no_paging_and_owner_fence() -> None:
    calls: list[httpx.Request] = []

    async def handle(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        await asyncio.sleep(0)
        return httpx.Response(
            200,
            json={
                "data": [{"id": "99"}] if len(calls) == 1 else [row(), row(), {"id": "56"}],
                "paging": {"next": "https://evil.invalid"},
            },
        )

    store = MemoryStore()
    provider = InstagramHashtagTrendProvider(
        store, owner_id=OWNER, enabled=True, synthetic=True, transport=httpx.MockTransport(handle)
    )
    assert await provider.discover(NOW) == ()
    assert provider.status()["status"] == "synthetic" and calls == []
    denied = await provider.search(uuid4(), request(), NOW)
    assert denied["status"] == "owner_only" and calls == []
    first, parallel = await asyncio.gather(
        provider.search(OWNER, request(), NOW), provider.search(OWNER, request(), NOW)
    )
    assert first["status"] == "ok" and parallel["status"] == "probe_exhausted"
    assert len(calls) == 3
    assert [r.url.path.rsplit("/", 1)[1] for r in calls] == [
        "ig_hashtag_search",
        "top_media",
        "recent_media",
    ]
    assert all(r.method == "GET" and r.url.host == "graph.facebook.com" for r in calls)
    assert all("access_token" not in r.url.params for r in calls)
    assert calls[1].url.params["fields"] == FIELDS
    assert calls[1].url.params["limit"] == "10"
    assert len(first["items"]["popular"]) == 2
    assert first["hashtag_id"] == "99"
    assert first["request_diagnostics"] == [
        {"endpoint": "ig_hashtag_search", "http_status": 200, "result_count": 1},
        {"endpoint": "top_media", "http_status": 200, "result_count": 3},
        {"endpoint": "recent_media", "http_status": 200, "result_count": 3},
    ]
    assert first["synthetic"] and first["live_test"] == "not_run"
    repeat = await provider.search(OWNER, request(), NOW + timedelta(minutes=1))
    assert repeat["cache_hit"] and repeat["fetched_at"] == first["fetched_at"]
    assert len(calls) == 3
    # Expired results never authorize another initial probe, even on a fresh provider.
    restarted = InstagramHashtagTrendProvider(
        store, owner_id=OWNER, enabled=True, synthetic=True, transport=httpx.MockTransport(handle)
    )
    assert (await restarted.search(OWNER, request(), NOW + timedelta(hours=1)))[
        "status"
    ] == "probe_exhausted"
    assert len(calls) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,status",
    [
        (10, "permissions_denied"),
        (200, "permissions_denied"),
        (190, "credentials_rejected"),
        (100, "invalid_request"),
        (4, "meta_rate_limit"),
    ],
)
async def test_meta_errors_stop_and_do_not_disclose_secrets(code: int, status: str) -> None:
    calls: list[httpx.Request] = []

    def handle(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": code,
                    "error_subcode": 33,
                    "message": "access_token=NEVER_PRINT_COOKIE_OR_SECRET",
                    "fbtrace_id": "secret",
                }
            },
        )

    result = await InstagramHashtagTrendProvider(
        MemoryStore(),
        owner_id=OWNER,
        enabled=True,
        synthetic=True,
        transport=httpx.MockTransport(handle),
    ).search(OWNER, request(), NOW)
    assert result["status"] == status and len(calls) == 1
    assert result["error"] == {
        "code": code, "subcode": 33, "http_status": 400,
        "message": "Сообщение Meta скрыто: содержит потенциально секретные данные.",
    }
    assert result["request_diagnostics"] == [{"endpoint": "ig_hashtag_search", "http_status": 400}]
    assert "NEVER_PRINT" not in json.dumps(result) and "secret" not in json.dumps(result)


def test_safe_meta_message_preserves_reason_and_hides_echoed_credentials() -> None:
    message = "(#10) Application does not have permission for this action"
    assert safe_error_message(message, "synthetic-token") == message
    for unsafe in (
        "Invalid synthetic-token", "access_token=small", "Bearer small",
        "cookie: small", "https://example.invalid/private", "person@example.invalid",
        "EAA" + "x" * 50,
    ):
        assert safe_error_message(unsafe, "synthetic-token") == (
            "Сообщение Meta скрыто: содержит потенциально секретные данные."
        )
    assert safe_error_message(None, "synthetic-token") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("data,status", [([], "hashtag_not_found"), ([None], "invalid_response")])
async def test_empty_hashtag_and_malformed_response(data: list[Any], status: str) -> None:
    provider = InstagramHashtagTrendProvider(
        MemoryStore(),
        owner_id=OWNER,
        enabled=True,
        synthetic=True,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"data": data})),
    )
    assert (await provider.search(OWNER, request(), NOW))["status"] == status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fail,status,count", [(False, "empty", 3), (True, "permissions_denied", 2)]
)
async def test_empty_media_and_permission_failure_on_second_edge(
    fail: bool, status: str, count: int
) -> None:
    calls: list[httpx.Request] = []

    def handle(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if len(calls) == 1:
            return httpx.Response(200, json={"data": [{"id": "99"}]})
        return (
            httpx.Response(400, json={"error": {"code": 10}})
            if fail
            else httpx.Response(200, json={"data": []})
        )

    provider = InstagramHashtagTrendProvider(
        MemoryStore(),
        owner_id=OWNER,
        enabled=True,
        synthetic=True,
        transport=httpx.MockTransport(handle),
    )
    result = await provider.search(OWNER, request(), NOW)
    assert result["status"] == status and len(calls) == count


@pytest.mark.asyncio
async def test_default_off_missing_file_and_timeout() -> None:
    provider = InstagramHashtagTrendProvider(MemoryStore(), owner_id=OWNER)
    assert provider.status()["status"] == "disabled"
    assert (await provider.search(OWNER, request(), NOW))["status"] == "disabled"
    provider.enabled = True
    assert (await provider.search(OWNER, request(), NOW))["status"] == "missing_credentials"

    def timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("MUST_NOT_EXPOSE_TOKEN", request=req)

    offline = InstagramHashtagTrendProvider(
        MemoryStore(),
        owner_id=OWNER,
        enabled=True,
        synthetic=True,
        transport=httpx.MockTransport(timeout),
    )
    result = await offline.search(OWNER, request(), NOW)
    assert result["status"] == "transport_error" and "MUST_NOT" not in json.dumps(result)


def test_credentials_private_file_no_symlink_and_secret_repr(tmp_path: Path) -> None:
    path = tmp_path / "credentials.json"
    path.write_text(
        json.dumps(
            {
                "access_token": "synthetic-only-secret-token",
                "ig_user_id": "123456",
                "facebook_app_id": "654321",
                "graph_version": "v25.0",
            }
        )
    )
    os.chmod(path, 0o600)
    assert "synthetic-only-secret-token" not in repr(credentials(path))
    os.chmod(path, 0o644)
    with pytest.raises(ValueError):
        credentials(path)
    alias = tmp_path / "alias"
    alias.symlink_to(path)
    with pytest.raises(OSError):
        credentials(alias)


@pytest.mark.parametrize("timestamp", [
    "2026-11-07T21:00:00Z", "2026-11-08T00:00:00+0300",
    " 2026-11-08T00:00:00+03:00 ", "2026-11-07T21:00:00.000000+00:00",
])
def test_timestamp_offsets_normalize_to_utc(timestamp: str) -> None:
    item = publication({**row(), "timestamp": timestamp}, NOW, "v25.0")
    assert item and item["published_at"] == "2026-11-07T21:00:00+00:00"
    assert item["timestamp_status"] == "valid"


@pytest.mark.parametrize("timestamp", ["2026-11-08T00:00:01+0000", "2026-11-09T00:00:00Z"])
def test_later_source_timestamp_is_retained_and_flagged(timestamp: str) -> None:
    item = publication({**row(), "timestamp": timestamp}, NOW, "v25.0")
    assert item and item["published_at"] is not None
    assert item["timestamp_status"] == "future"


@pytest.mark.parametrize("timestamp", ["bad", "2026-11-08T00:00:00", None, 12345])
def test_unusable_timestamp_is_distinct_from_absent_field(timestamp: Any) -> None:
    item = publication({**row(), "timestamp": timestamp}, NOW, "v25.0")
    assert item and item["published_at"] is None and item["timestamp_status"] == "invalid"
    missing = publication({"id": "55"}, NOW, "v25.0")
    assert missing and missing["timestamp_status"] == "missing"
