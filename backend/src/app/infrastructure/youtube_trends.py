"""YouTube Data API v3 metadata only; live transport is explicitly owner-gated.

No OAuth, media acquisition, Shorts inference, API-derived summaries or growth.
HTTP injection exercises the exact same parser/budget/cache in offline previews.
"""

import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime, time, timedelta
from typing import Any, cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

from app.trends.contracts import (
    Metric,
    MetricSeries,
    Observation,
    ProviderInfo,
    Rights,
    Text,
    TrendItem,
)
from app.trends.storage import TrendStore

PROVIDER = "youtube-data-v3"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
API = "https://www.googleapis.com/youtube/v3/"
METRIC_DEFINITION = "youtube-data-v3-statistics-2026-08-24"
PT = ZoneInfo("America/Los_Angeles")
# Ten authored search profiles, four six-hour slots: at most 40 initial searches.
# Categories are Silver Bullet search folders, not YouTube video categories.
TOPICS = (
    ("study", "study tips"),
    ("study", "learning routine"),
    ("work", "work life"),
    ("work", "career tips"),
    ("humor", "comedy sketch"),
    ("humor", "relatable humor"),
    ("technology", "technology tips"),
    ("business", "small business"),
    ("sport", "workout tips"),
    ("lifestyle", "daily routine"),
)


def next_reset(now: datetime) -> datetime:
    return datetime.combine(now.astimezone(PT).date() + timedelta(days=1), time(), PT).astimezone(
        UTC
    )


def slot_start(now: datetime, hours: int) -> datetime:
    return datetime.fromtimestamp(int(now.timestamp()) // (hours * 3600) * hours * 3600, UTC)


def thumbnail(value: str | None, source_id: str) -> str | None:
    url = urlsplit(value or "")
    return (
        value
        if (
            url.scheme == "https"
            and url.netloc == "i.ytimg.com"
            and re.fullmatch(
                rf"/vi(?:_webp)?/{re.escape(source_id)}/[A-Za-z0-9_-]+\.(jpg|webp)", url.path
            )
            and not url.query
            and not url.fragment
        )
        else None
    )


def parse_video(raw: dict[str, Any], at: datetime, topics: tuple[str, ...]) -> TrendItem | None:
    """Reject incomplete/unavailable records individually; preserve absent vs zero counters."""
    try:
        source_id = raw["id"]
        if not isinstance(source_id, str) or not VIDEO_ID.fullmatch(source_id):
            return None
        snippet, details, status = raw["snippet"], raw["contentDetails"], raw["status"]
        if status.get("privacyStatus") != "public" or status.get("uploadStatus") != "processed":
            return None
        if snippet.get("liveBroadcastContent", "none") != "none":
            return None
        # No region-restricted/age-restricted preview without an official player.
        if details.get("regionRestriction") or details.get("contentRating", {}).get("ytRating"):
            return None
        duration = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", details["duration"])
        if not duration:
            return None
        seconds = sum(
            int(value or 0) * multiplier
            for value, multiplier in zip(duration.groups(), (3600, 60, 1), strict=True)
        )
        if not 0 < seconds < 240:
            return None
        published = datetime.fromisoformat(snippet["publishedAt"].replace("Z", "+00:00"))
        if published.tzinfo is None or published > at:
            return None
        title, channel, channel_id = snippet["title"], snippet["channelTitle"], snippet["channelId"]
        if not all(
            isinstance(value, str) and value.strip() for value in (title, channel, channel_id)
        ):
            return None
        metrics: list[MetricSeries] = []
        stats = raw.get("statistics", {})
        for name, field in (
            ("views", "viewCount"),
            ("likes", "likeCount"),
            ("comments", "commentCount"),
        ):
            value = stats.get(field)
            if isinstance(value, str) and re.fullmatch(r"\d{1,20}", value):
                metrics.append(
                    MetricSeries(
                        name=cast(Metric, name),
                        observations=(Observation(at=at, value=int(value)),),
                    )
                )
        covers = snippet.get("thumbnails", {})
        cover = next(
            (
                safe
                for quality in ("high", "medium", "default")
                if (safe := thumbnail(covers.get(quality, {}).get("url"), source_id))
            ),
            None,
        )
        return TrendItem(
            id=f"youtube-{source_id.lower()}-{hashlib.sha256(source_id.encode()).hexdigest()[:8]}",
            provider=PROVIDER,
            source_id=source_id,
            platform="youtube",
            title=Text(ru=title, en=title),
            description=Text(ru="", en=""),
            hashtags=(),
            topic_ids=topics,
            published_at=published,
            updated_at=at,
            channel_title=channel,
            channel_id=channel_id,
            duration_seconds=seconds,
            api_version="youtube-data-v3",
            metric_definition=METRIC_DEFINITION,
            rights=Rights(
                display=True,
                cover=bool(cover),
                link=True,
                creative_summary=False,
                expires_at=at + timedelta(hours=24),
            ),
            # These are authored search topics, not a summary of third-party material.
            theme=Text(ru="", en=""),
            technique=Text(ru="", en=""),
            metrics=tuple(metrics),
            cover_path=cover,
            permalink=f"https://www.youtube.com/watch?v={source_id}",
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


class CollectionStopped(Exception):
    """Sanitized status only; never include a request, key or provider error body."""


class YouTubeTrendProvider:
    def __init__(
        self,
        store: TrendStore,
        *,
        enabled: bool = False,
        policy_ready: bool = False,
        api_key: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        synthetic: bool = False,
    ) -> None:
        self.store, self.enabled, self.policy_ready = store, enabled, policy_ready
        self.api_key, self.transport, self.synthetic = api_key, transport, synthetic
        # Synthetic mode is impossible with a default live transport or a real key.
        if synthetic and (not isinstance(transport, httpx.MockTransport) or api_key):
            raise ValueError("Synthetic provider requires MockTransport and no API key")
        self._info = ProviderInfo(
            id=PROVIDER,
            name="YouTube",
            platform="youtube",
            synthetic=synthetic,
            active=self.available,
            popular_metric="views",
            max_age_hours=24,
            growth_allowed=False,
            status=self.configuration_status,
        )

    @property
    def available(self) -> bool:
        return self.synthetic or bool(self.enabled and self.policy_ready and self.api_key)

    @property
    def configuration_status(self) -> str:
        if self.synthetic:
            return "synthetic"
        if not self.enabled:
            return "disabled"
        if not self.policy_ready:
            return "policy_required"
        return "empty" if self.api_key else "not_configured"

    def info(self) -> ProviderInfo:
        return self._info

    async def discover(self, now: datetime) -> tuple[TrendItem, ...]:
        # GET and saving ideas read cache only; never create claims or consume quota.
        if not self.available:
            return ()
        state = await self.store.state()
        self._info = self._info.model_copy(
            update={
                "status": "synthetic" if self.synthetic else state.get("status", "empty"),
                "last_success_at": state.get("last_success_at"),
                "retry_at": state.get("retry_at"),
            }
        )
        return await self.store.items(now)

    async def request(
        self,
        method: str,
        params: dict[str, str],
        now: datetime,
        hours: int,
    ) -> dict[str, Any]:
        if not self.available or method not in ("search", "videos"):
            raise CollectionStopped(self.configuration_status)
        key = hashlib.sha256(
            json.dumps(
                [method, params, slot_start(now, hours).isoformat()], sort_keys=True
            ).encode()
        ).hexdigest()
        cached = await self.store.response(key, now)
        if cached is not None:
            return cached
        state = await self.store.state()
        if state.get("retry_at") and state["retry_at"] > now:
            raise CollectionStopped(state["status"])
        if not await self.store.claim(key, now, slot_start(now, hours) + timedelta(hours=hours)):
            # Another process owns it, or a previous response was lost. Never blind retry.
            raise CollectionStopped("coalesced")
        bucket, limit = ("search", 40) if method == "search" else ("details", 520)
        async with httpx.AsyncClient(
            transport=self.transport,
            timeout=10,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            for attempt in range(2):
                charged_at = now if self.synthetic else datetime.now(UTC)
                if not await self.store.reserve(bucket, charged_at, limit):
                    await self.store.set_state("quota_exceeded", retry_at=next_reset(charged_at))
                    raise CollectionStopped("quota_exceeded")
                try:
                    async with client.stream(
                        "GET",
                        API + method,
                        params=params,
                        headers={"X-Goog-Api-Key": self.api_key or "synthetic-fixture"},
                    ) as response:
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            if len(body) > 2_000_000:
                                raise ValueError("oversized")
                        decoded: Any = json.loads(body)
                        if not isinstance(decoded, dict):
                            raise ValueError("invalid")
                        data = cast(dict[str, Any], decoded)
                        if response.status_code == 200:
                            entries = data.get("items", [])
                            if not isinstance(entries, list):
                                raise ValueError("invalid items")
                            checked_entries = cast(list[Any], entries)
                            if any(not isinstance(entry, dict) for entry in checked_entries) or len(
                                checked_entries
                            ) > 50:
                                raise ValueError("invalid items")
                            fetched_at = now if self.synthetic else datetime.now(UTC)
                            result: dict[str, Any] = {"body": data, "at": fetched_at.isoformat()}
                            await self.store.complete(key, result)
                            return result
                        reasons = {
                            entry.get("reason") for entry in data.get("error", {}).get("errors", [])
                        }
                        if reasons.intersection({"quotaExceeded", "dailyLimitExceeded"}):
                            await self.store.set_state("quota_exceeded", retry_at=next_reset(now))
                            raise CollectionStopped("quota_exceeded")
                        retryable = response.status_code == 429 or response.status_code >= 500
                        retry_after = response.headers.get("Retry-After", "")
                        if retryable and retry_after.isdigit():
                            await self.store.set_state(
                                "unavailable",
                                retry_at=charged_at
                                + timedelta(seconds=max(60, min(int(retry_after), 86400))),
                            )
                            raise CollectionStopped("unavailable")
                        if not retryable:
                            await self.store.set_state(
                                "unavailable", retry_at=now + timedelta(hours=6)
                            )
                            raise CollectionStopped("unavailable")
                except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                    pass
                if attempt == 0:
                    await asyncio.sleep(0.25)
        await self.store.set_state("unavailable", retry_at=now + timedelta(minutes=5))
        raise CollectionStopped("unavailable")

    async def details(
        self,
        ids: tuple[str, ...],
        topics: dict[str, tuple[str, ...]],
        now: datetime,
    ) -> int:
        if not ids:
            return 0
        result = await self.request(
            "videos",
            {
                "part": "snippet,contentDetails,statistics,status",
                "id": ",".join(sorted(set(ids))),
                "fields": (
                    "items(id,snippet(title,channelId,channelTitle,publishedAt,thumbnails,"
                    "liveBroadcastContent),contentDetails(duration,regionRestriction,contentRating),"
                    "statistics(viewCount,likeCount,commentCount),status(privacyStatus,uploadStatus))"
                ),
            },
            now,
            2,
        )
        at = datetime.fromisoformat(result["at"])
        parsed = tuple(
            item
            for raw in result["body"].get("items", [])
            if (item := parse_video(raw, at, topics.get(raw.get("id"), ())))
            and item.source_id in ids
        )
        found = {item.source_id for item in parsed}
        await self.store.put(
            parsed, tuple(source_id for source_id in ids if source_id not in found), at
        )
        return len(parsed)

    async def collect(
        self,
        now: datetime,
        *,
        profiles: tuple[int, ...] = tuple(range(10)),
        language: str = "en",
        region: str = "US",
        max_pages: int = 1,
    ) -> str:
        if not self.available:
            return self.configuration_status
        if (
            not 1 <= max_pages <= 2
            or not 1 <= len(profiles) <= 10
            or any(index not in range(10) for index in profiles)
            or language not in ("ru", "en")
            or not re.fullmatch(r"[A-Z]{2}", region)
        ):
            raise ValueError("Invalid collection profile")
        await self.store.purge(now)
        existing = {item.source_id: item for item in await self.store.items(now)}
        try:
            for index in dict.fromkeys(profiles):
                topic, query = TOPICS[index]
                token = ""
                for _ in range(max_pages):
                    params = {
                        "part": "snippet",
                        "type": "video",
                        "q": query,
                        "order": "date",
                        "maxResults": "50",
                        "videoDuration": "short",
                        "safeSearch": "strict",
                        "relevanceLanguage": language,
                        "regionCode": region,
                        "publishedAfter": (slot_start(now, 6) - timedelta(days=30)).isoformat(),
                        "fields": "items(id/videoId),nextPageToken",
                    }
                    if token:
                        params["pageToken"] = token
                    search = await self.request("search", params, now, 6)
                    ids = tuple(
                        dict.fromkeys(
                            raw["id"]["videoId"]
                            for raw in search["body"].get("items", [])
                            if isinstance(raw.get("id"), dict)
                            and isinstance(raw["id"].get("videoId"), str)
                            and VIDEO_ID.fullmatch(raw["id"]["videoId"])
                        )
                    )[:50]
                    topics = {
                        source_id: tuple(
                            sorted(
                                {
                                    topic,
                                    *(
                                        existing[source_id].topic_ids
                                        if source_id in existing
                                        else ()
                                    ),
                                }
                            )
                        )
                        for source_id in ids
                    }
                    await self.details(ids, topics, now)
                    token = search["body"].get("nextPageToken", "")
                    if not isinstance(token, str) or not token or len(token) > 512:
                        break
            # Revalidate the bounded active pool every two hours, metadata/status included.
            pool = await self.store.items(now)
            stale = [item for item in pool if item.updated_at <= now - timedelta(hours=2)]
            for offset in range(0, len(stale), 50):
                batch = stale[offset : offset + 50]
                await self.details(
                    tuple(item.source_id for item in batch),
                    {item.source_id: item.topic_ids for item in batch},
                    now,
                )
            await self.store.set_state("ready", success=now)
            return "ready"
        except CollectionStopped as error:
            return str(error)
