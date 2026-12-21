"""Private operator facade over the existing service lifecycle and PostgreSQL lock."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from pydantic import SecretStr
from sqlalchemy import text

from app.infrastructure.instagram_service_auth import FacebookServiceAuth, ServiceAuthError
from app.infrastructure.persistence.instagram_hashtags import SqlHashtagStore, cache_key
from app.trends.fresh import TOPICS, FreshFeed


class InstagramServiceOperator:
    def __init__(self, auth: FacebookServiceAuth, store: SqlHashtagStore) -> None:
        self.auth, self.store = auth, store

    @asynccontextmanager
    async def locked(self) -> AsyncGenerator[None]:
        lock = int(cache_key("service-lock:" + self.auth.config.namespace)[:15], 16)
        async with self.store.sessions() as session:
            if not await session.scalar(text("SELECT pg_try_advisory_lock(:lock)"), {"lock": lock}):
                raise ServiceAuthError("operation_in_progress")
            try:
                yield
            finally:
                await session.execute(text("SELECT pg_advisory_unlock(:lock)"), {"lock": lock})

    async def status(self, now: datetime) -> dict[str, Any]:
        result = await self.auth.status(now)
        feed = FreshFeed(self.store, self.auth.config.namespace)
        updates = [
            page["last_updated_at"]
            for category in TOPICS
            if (page := await feed.read(now, category))["last_updated_at"]
        ]
        result["last_updated_at"] = max(updates) if updates else None
        config = self.auth.config
        result.update(
            test_oauth_allowed=config.owner_test_allowed and bool(config.app_secret),
            public_data_approved=config.policy_approved,
            automatic_collection_enabled=config.collection_allowed and config.schedule_enabled,
        )
        return result

    async def start(self, now: datetime, binding: str) -> str:
        return await self.auth.start(now, binding)

    async def callback(
        self, state: str, code: SecretStr | None, now: datetime, binding: str
    ) -> None:
        async with self.locked():
            if code is None:
                await self.auth.consume_state(state, now, binding)
                raise ServiceAuthError("consent_denied")
            await self.auth.connect(state, code, now, binding)

    async def check(self, now: datetime) -> None:
        async with self.locked():
            try:
                await self.auth.check(now)
            finally:
                status = await self.auth.status(now)
                if status["state"] == "access_revoked":
                    await self.store.purge_fresh(now, self.auth.config.namespace, revoke=True)

    async def disconnect(self, now: datetime) -> None:
        async with self.locked():
            await self.auth.disconnect(now, "operator_disconnected")
            await self.store.purge_fresh(now, self.auth.config.namespace, revoke=True)
