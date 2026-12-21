"""Cached recent video catalog; browser reads never trigger collection."""

from datetime import datetime, timedelta
from typing import Any, Protocol

from app.trends.hashtag import HashtagSearch

TOPICS = {
    "study": ("study", "studywithme", "studytips"),
    "work": ("work", "productivity", "workfromhome"),
    "humor": ("humor", "comedy", "funny"),
    "lifestyle": ("lifestyle", "dailyvlog"),
    "creativity": ("creativity", "creativeprocess"),
    "other": (),
}


class FreshStore(Protocol):
    async def cached(self, key: str, now: datetime) -> dict[str, Any] | None: ...
    async def cache(self, key: str, value: dict[str, Any], expires: datetime) -> None: ...
    async def reserve_refresh(self, account: str, tag: str, now: datetime) -> str: ...


class FreshFeed:
    def __init__(
        self, store: FreshStore, namespace: str, *, synthetic: bool = False, enabled: bool = True
    ) -> None:
        self.store, self.namespace, self.synthetic = store, namespace, synthetic
        self.enabled = enabled

    def key(self, tag: str) -> str:
        return f"fresh:{self.namespace}:{self.synthetic}:{tag}"

    async def read(self, now: datetime, category: str = "study", tag: str = "") -> dict[str, Any]:
        if category not in TOPICS:
            raise ValueError("Invalid topic")
        tags = (HashtagSearch.normalize(tag),) if tag.strip() else TOPICS[category]
        items: dict[str, Any] = {}
        updates: list[str] = []
        results: list[dict[str, Any]] = []
        for name in tags:
            result = await self.store.cached(self.key(name), now)
            results.append(
                {"hashtag": name, "status": result["status"] if result else "not_cached"}
            )
            if not result:
                continue
            updates.append(result["fetched_at"])
            for item in result.get("items", []):
                if item["type"] == "video":
                    items.setdefault(item["id"], item)
        connection = await self.store.cached(f"service:{self.namespace}", now) or {}
        state = connection.get("state", "not_connected")
        if not self.enabled:
            state = "not_connected"
        expires = connection.get("expires_at")
        checked = connection.get("checked_at")
        if state == "active" and (
            not expires
            or datetime.fromisoformat(expires) <= now
            or not checked
            or datetime.fromisoformat(checked) <= now - timedelta(hours=24)
        ):
            state = "reconnect_required"
        if not self.synthetic and state != "active":
            items.clear()
        ordered = sorted(
            items.values(), key=lambda item: item.get("published_at") or "", reverse=True
        )
        return {
            "status": "ok" if ordered else "empty",
            "synthetic": self.synthetic,
            "items": ordered[:150],
            "topics": TOPICS,
            "hashtags": results,
            "last_updated_at": max(updates) if updates else None,
            "connection": "synthetic" if self.synthetic else state,
            "expires_at": connection.get("expires_at"),
            "warning": connection.get("warning", False),
        }
