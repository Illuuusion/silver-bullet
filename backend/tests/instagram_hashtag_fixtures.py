"""Authored public metadata fixtures. This module has no real network transport."""

from datetime import UTC, datetime, timedelta

import httpx

from app.infrastructure.persistence.instagram_hashtags import SqlHashtagStore


class OfflinePreviewHashtagStore(SqlHashtagStore):
    """Repeatable fixture after cache expiry, selected only with MockTransport.

    Live reservation limits are enforced by SqlHashtagStore and tested separately.
    """

    async def reserve(self, account: str, tag: str, now: datetime) -> str:
        return "reserved"


def hashtag_transport() -> httpx.MockTransport:
    now = datetime.now(UTC)

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.host == "graph.facebook.com"
        assert "access_token" not in request.url.params
        if request.url.path.endswith("ig_hashtag_search"):
            return httpx.Response(200, json={"data": [{"id": "178000000000001"}]})
        common = {"timestamp": (now - timedelta(hours=2)).isoformat()}
        rows = [
            {
                **common,
                "id": "180000000000001",
                "media_type": "IMAGE",
                "permalink": "https://www.instagram.com/p/SBoffline001/",
                "caption": "SYNTHETIC · Учебный стол / Study desk — вымышленная публикация.",
                "like_count": 42,
                "comments_count": 0,
            },
            {
                **common,
                "id": "180000000000002",
                "media_type": "VIDEO",
                "permalink": "https://www.instagram.com/reel/SBoffline002/",
                "caption": "SYNTHETIC · Пример видео; формат Reel по VIDEO не подтверждается.",
                "media_url": "https://scontent.cdninstagram.com/never-fetch.mp4",
            },
            {
                "id": "180000000000003",
                "media_type": "CAROUSEL_ALBUM",
                "permalink": "https://www.instagram.com/p/SBoffline003/",
            },
        ]
        if request.url.path.endswith("recent_media"):
            rows = rows[:2]
        return httpx.Response(200, json={"data": rows, "paging": {"next": "NEVER_FOLLOW"}})

    return httpx.MockTransport(handle)
