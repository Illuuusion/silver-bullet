"""Synthetic-only fixtures. All HTTP is intercepted by MockTransport."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.instagram_fresh import collect
from app.infrastructure.instagram_hashtag_trends import InstagramHashtagTrendProvider
from app.infrastructure.instagram_manual_search import ManualInstagramSearch
from app.infrastructure.persistence.instagram_hashtags import SqlHashtagStore
from app.trends.fresh import TOPICS, FreshFeed


def transport(now: datetime, calls: list[httpx.Request]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.url.host == "graph.facebook.com"
        if request.url.path.endswith("ig_hashtag_search"):
            return httpx.Response(200, json={"data": [{"id": "178000000000001"}]})
        assert request.url.path.endswith("recent_media")
        rows = [
            {
                "id": "180000000000001",
                "media_type": "VIDEO",
                "permalink": "https://www.instagram.com/p/SBfresh001/",
                "timestamp": (now - timedelta(hours=2)).isoformat(),
                "like_count": 42,
                "comments_count": 0,
                "caption": "Synthetic study caption",
            },
            {
                "id": "180000000000002",
                "media_type": "VIDEO",
                "permalink": "https://www.instagram.com/reel/SBfresh002/",
                "timestamp": (now - timedelta(hours=3)).isoformat(),
            },
            {"id": "180000000000003", "media_type": "IMAGE"},
        ]
        return httpx.Response(
            200, json={"data": rows + rows[:1], "paging": {"next": "NEVER_FOLLOW"}}
        )

    return httpx.MockTransport(handle)


async def seed_fresh(sessions: async_sessionmaker[AsyncSession]) -> FreshFeed:
    now = datetime.now(UTC)
    store = SqlHashtagStore(sessions)
    feed = FreshFeed(store, "synthetic-fresh-preview", synthetic=True)
    adapter = InstagramHashtagTrendProvider(store, synthetic=True, transport=transport(now, []))
    # Each fixture account follows the same bounded GET policy.
    for category, tags in TOPICS.items():
        for tag in tags:
            await collect(
                feed,
                adapter,
                SecretStr("synthetic-never-live"),
                "synthetic-" + category,
                "v25.0",
                tag,
                now,
            )
    return feed


async def seed_manual(
    sessions: async_sessionmaker[AsyncSession], owner: UUID
) -> ManualInstagramSearch:
    from app.infrastructure.instagram_service_auth import FacebookServiceAuth, ServiceSettings
    from app.infrastructure.oauth_local import InMemoryTokenVault

    config = ServiceSettings(
        enabled=True,
        app_id="10001",
        page_id="10002",
        ig_user_id="10003",
        policy_approved=True,
        owner_approved=True,
        manual_search_enabled=True,
        manual_search_user_ids=frozenset({owner}),
        app_secret=SecretStr("synthetic-never-live"),
    )
    store, vault = SqlHashtagStore(sessions), InMemoryTokenVault()
    now = datetime.now(UTC)
    reference = await vault.store("synthetic-never-live")
    await store.cache(
        "service:" + config.namespace,
        {
            "state": "active",
            "checked_at": now.isoformat(),
            "expires_at": (now + timedelta(days=1)).isoformat(),
            "vault_reference": reference,
        },
        now + timedelta(days=1),
    )
    adapter = InstagramHashtagTrendProvider(store, synthetic=True, transport=transport(now, []))
    return ManualInstagramSearch(config, store, adapter, FacebookServiceAuth(config, store, vault))
