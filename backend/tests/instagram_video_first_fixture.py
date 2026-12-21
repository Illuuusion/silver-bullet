"""Fixed anonymized structure of the first #study probe, never actual API content.

Counts/missingness follow the saved audit. IDs, links, captions, dates and metrics
are authored examples. No credentials, original timestamps or network are used.
"""

from copy import deepcopy
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.infrastructure.instagram_hashtag_trends import InstagramHashtagTrendProvider, publication
from app.trends.hashtag import HashtagSearch

FETCHED = datetime(2026, 11, 8, 17, 55, 44, tzinfo=UTC)


def snapshot() -> dict[str, Any]:
    items: dict[str, list[dict[str, Any]]] = {"popular": [], "recent": []}
    for mode in items:
        for index in range(10):
            kind = ("IMAGE" if index < 3 else "CAROUSEL_ALBUM") if mode == "popular" else (
                "CAROUSEL_ALBUM" if index == 3 else "VIDEO"
            )
            raw: dict[str, Any] = {
                "id": str(180000000000000 + (100 if mode == "recent" else 0) + index),
                "media_type": kind,
                "permalink": f"https://www.instagram.com/p/SBvideo{mode}{index:02d}/",
                "timestamp": "2026-11-08T17:54:00+0000",
                "caption": f"SYNTHETIC · {mode} {index + 1:02d} · Учебная идея / Study idea",
                "comments_count": index,
            }
            if mode == "popular" or index < 6:
                raw["like_count"] = index * 7
            item = publication(raw, FETCHED, "v25.0")
            assert item is not None
            if mode == "recent" and index == 9:
                # Exact lost timestamp cannot be recovered: reproduce legacy missingness.
                item["published_at"] = None
                item["timestamp_status"] = "legacy_unavailable"
            items[mode].append(item)
    return {"status": "ok", "synthetic": True, "cache_hit": True,
            "fetched_at": FETCHED.isoformat(), "requests_sent": 0,
            "items": items, "source": "instagram-hashtag-facebook"}


class VideoFirstPreviewProvider(InstagramHashtagTrendProvider):
    async def current(self, owner: UUID, now: datetime) -> dict[str, Any]:
        if owner != self.owner_id:
            return {"status": "owner_only", "items": {"popular": [], "recent": []}}
        return deepcopy(snapshot())

    async def search(self, owner: UUID, body: HashtagSearch, now: datetime) -> dict[str, Any]:
        # This fixed preview cannot start an HTTP request or reserve/reset a ledger.
        return await self.current(owner, now)
