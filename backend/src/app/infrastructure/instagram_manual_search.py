"""Explicit team commands reuse recent_media, vault and the durable quota ledger."""

from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from app.infrastructure.instagram_fresh import collect
from app.infrastructure.instagram_hashtag_trends import InstagramHashtagTrendProvider
from app.infrastructure.instagram_service_auth import (
    FacebookServiceAuth,
    ServiceAuthError,
    ServiceSettings,
    ServiceStore,
)
from app.trends.fresh import FreshFeed
from app.trends.hashtag import HashtagSearch


class ManualStore(ServiceStore, Protocol):
    def service_operation(self, namespace: str) -> AbstractAsyncContextManager[bool]: ...
    async def purge_fresh(self, now: datetime, namespace: str, *, revoke: bool = False) -> None: ...


class ManualInstagramSearch:
    def __init__(
        self,
        config: ServiceSettings,
        store: ManualStore,
        adapter: InstagramHashtagTrendProvider,
        auth: FacebookServiceAuth | None,
        *,
        read_only: bool = False,
    ) -> None:
        self.config, self.store, self.adapter, self.auth = config, store, adapter, auth
        self.read_only = read_only
        self.feed = FreshFeed(store, config.namespace + ":manual-v1", synthetic=adapter.synthetic)

    def result(self, status: str, **extra: Any) -> dict[str, Any]:
        return {"status": status, "synthetic": self.adapter.synthetic, "items": [], **extra}

    def gate(self, user: UUID) -> str | None:
        if self.read_only:
            return "read_only"
        if self.config.operator_search_allowed(user):
            return None if self.auth is not None else "not_connected"
        if not self.config.collection_allowed:
            return (
                "operator_only"
                if self.config.operator_search_enabled
                else "public_content_disabled"
            )
        if not self.config.manual_search_enabled:
            return "manual_search_disabled"
        if user not in self.config.manual_search_user_ids:
            return "team_only"
        if self.auth is None:
            return "not_connected"
        return None

    async def status(self, user: UUID, now: datetime) -> dict[str, Any]:
        blocked = self.gate(user)
        if blocked:
            return self.result(blocked, can_search=False)
        assert self.auth is not None
        connection = await self.auth.status(now)
        ready = connection["state"] in {"active", "expiring_soon"}
        return self.result(
            "ready" if ready else connection.get("reason") or connection["state"],
            can_search=ready,
        )

    async def search(self, user: UUID, body: HashtagSearch, now: datetime) -> dict[str, Any]:
        status = await self.status(user, now)
        if not status["can_search"]:
            return status
        assert self.auth is not None
        async with self.store.service_operation(self.config.namespace) as acquired:
            if not acquired:
                return self.result("operation_in_progress", can_search=True)
            # Rotation/revocation may have completed while this request waited for a lock.
            status = await self.status(user, now)
            if not status["can_search"]:
                return status
            await self.store.purge_fresh(now, self.feed.namespace)
            key = self.feed.key(body.hashtag)
            cached = await self.store.cached(key, now)
            if cached:
                return self.projection(cached, cache_hit=True)
            try:
                token = await self.auth.cached_token(now, manual_user=user)
            except ServiceAuthError as error:
                await self.auth.record_failure(now, str(error))
                return self.result(str(error), can_search=False)
            outcome = await collect(
                self.feed,
                self.adapter,
                token,
                self.config.ig_user_id,
                self.config.graph_version,
                body.hashtag,
                now,
                manual=True,
                manual_user=user,
            )
            if outcome not in {"ok", "empty", "cached"}:
                await self.auth.record_failure(now, outcome)
                if outcome == "access_revoked":
                    await self.store.purge_fresh(now, self.feed.namespace, revoke=True)
                return self.result(outcome, can_search=True)
            cached = await self.store.cached(key, now)
            return self.projection(cached or {"status": "empty"}, cache_hit=False)

    def projection(self, cached: dict[str, Any], *, cache_hit: bool) -> dict[str, Any]:
        # Only normalized metadata leaves the server. Never vault refs or HTTP diagnostics.
        items = {item["id"]: item for item in cached.get("items", []) if item["type"] == "video"}
        return self.result(
            cached["status"],
            items=list(items.values())[:20],
            fetched_at=cached.get("fetched_at"),
            cache_hit=cache_hit,
            can_search=True,
        )
