"""Authored Data API response fixtures, never calls any external endpoint."""

from datetime import datetime, timedelta
from typing import Any

import httpx

from app.infrastructure.youtube_trends import TOPICS


def video(index: int, now: datetime) -> dict[str, Any]:
    topics = (
        "Study routine",
        "Study notes",
        "Work day",
        "Career ideas",
        "Comedy roles",
        "Everyday humor",
        "Technology tip",
        "Small business",
        "Workout routine",
        "Daily ritual",
    )
    return {
        "id": f"SBdemo{index:05d}",
        "snippet": {
            "title": f"Synthetic · {topics[index % 10]}",
            "channelTitle": "Synthetic Studio · YouTube fixture",
            "channelId": "UC" + "S" * 22,
            "publishedAt": (now - timedelta(hours=index + 1)).isoformat(),
            "liveBroadcastContent": "none",
            "thumbnails": {},
        },
        "contentDetails": {"duration": f"PT{30 + index * 10}S"},
        "statistics": {"viewCount": str(index * 100), "likeCount": "0"} if index != 2 else {},
        "status": {"privacyStatus": "public", "uploadStatus": "processed"},
    }


def transport(now: datetime, calls: list[httpx.Request]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/search"):
            index = next(
                i for i, (_, query) in enumerate(TOPICS) if query == request.url.params["q"]
            )
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": {"videoId": f"SBdemo{index:05d}"}},
                        {"id": {"videoId": f"SBdemo{index:05d}"}},
                    ]
                },
            )
        ids = request.url.params["id"].split(",")
        return httpx.Response(
            200, json={"items": [video(int(identity[-5:]), now) for identity in ids]}
        )

    return httpx.MockTransport(handle)
