"""Committed, cross-process one-shot reservations in the existing trends ledger.

No new schema. No token, URL, raw error, cursor or external payload is persisted.
The ledger is service-account scoped; publication caches are additionally owner scoped.
"""

import hashlib
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


def cache_key(value: str) -> str:
    return hashlib.sha256(("instagram-hashtag-v1:" + value).encode()).hexdigest()


class SqlHashtagStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    @asynccontextmanager
    async def service_operation(self, namespace: str) -> AsyncGenerator[bool]:
        # Same lock as the operator's check/connect/disconnect/refresh commands.
        lock = int(cache_key("service-lock:" + namespace)[:15], 16)
        async with self.sessions() as session:
            acquired = await session.scalar(
                text("SELECT pg_try_advisory_lock(:lock)"), {"lock": lock}
            )
            try:
                yield bool(acquired)
            finally:
                if acquired:
                    await session.execute(text("SELECT pg_advisory_unlock(:lock)"), {"lock": lock})

    async def cached(self, key: str, now: datetime) -> dict[str, Any] | None:
        async with self.sessions() as session:
            return await session.scalar(
                text("SELECT response FROM trend_requests WHERE key=:key AND expires_at>:now"),
                {"key": cache_key(key), "now": now},
            )

    async def cache(self, key: str, value: dict[str, Any], expires: datetime) -> None:
        async with self.sessions.begin() as session:
            await session.execute(
                text("""INSERT INTO trend_requests(key,response,expires_at)
                VALUES (:key,CAST(:value AS jsonb),:expires)
                ON CONFLICT(key) DO UPDATE SET response=EXCLUDED.response,
                expires_at=EXCLUDED.expires_at"""),
                {"key": cache_key(key), "value": json.dumps(value), "expires": expires},
            )

    async def consume(self, key: str, now: datetime) -> dict[str, Any] | None:
        async with self.sessions.begin() as session:
            return await session.scalar(
                text(
                    "DELETE FROM trend_requests WHERE key=:key "
                    "AND expires_at>:now RETURNING response"
                ),
                {"key": cache_key(key), "now": now},
            )

    async def reserve(self, account: str, tag: str, now: datetime) -> str:
        key = cache_key("ledger:" + account)
        async with self.sessions.begin() as session:
            # Held only for the reservation transaction, never across HTTP.
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:lock)"),
                {"lock": int(key[:15], 16)},
            )
            state: dict[str, Any] = await session.scalar(
                text("SELECT response FROM trend_requests WHERE key=:key FOR UPDATE"),
                {"key": key},
            ) or {"tags": {}, "requests": [], "probe_spent": False}
            tags = {
                name: at
                for name, at in state["tags"].items()
                if datetime.fromisoformat(at) > now - timedelta(days=7)
            }
            requests = [
                at
                for at in state["requests"]
                if datetime.fromisoformat(at) > now - timedelta(hours=1)
            ]
            if tag not in tags and len(tags) >= 30:
                return "hashtag_limit"
            if len(requests) + 3 > 3:
                return "rate_limit"
            if state["probe_spent"]:
                return "probe_exhausted"
            # Conservatively reserve all three before the first HTTP, including failures.
            tags[tag] = now.isoformat()
            state = {
                "tags": tags,
                "requests": requests + [now.isoformat()] * 3,
                "probe_spent": True,
            }
            await session.execute(
                text("""INSERT INTO trend_requests(key,response,expires_at)
                VALUES (:key,CAST(:value AS jsonb),:expires)
                ON CONFLICT(key) DO UPDATE SET response=EXCLUDED.response"""),
                {
                    "key": key,
                    "value": json.dumps(state),
                    "expires": datetime(2099, 1, 1, tzinfo=UTC),
                },
            )
            return "reserved"

    async def reserve_refresh(self, account: str, tag: str, now: datetime) -> str:
        # Separate catalog policy; the one-shot probe reservation is never changed.
        key = cache_key("fresh-ledger:" + account)
        legacy = cache_key("ledger:" + account)
        async with self.sessions.begin() as session:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": int(legacy[:15], 16)}
            )
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": int(key[:15], 16)}
            )
            state: dict[str, Any] = await session.scalar(
                text("SELECT response FROM trend_requests WHERE key=:key FOR UPDATE"), {"key": key}
            ) or {"tags": {}, "requests": [], "leases": {}}
            probe: dict[str, Any] = (
                await session.scalar(
                    text("SELECT response FROM trend_requests WHERE key=:key"), {"key": legacy}
                )
                or {}
            )
            for name, at in probe.get("tags", {}).items():
                state["tags"][name] = max(state["tags"].get(name, at), at)
            tags = {
                name: at
                for name, at in state["tags"].items()
                if datetime.fromisoformat(at) > now - timedelta(days=7)
            }
            requests = [
                at
                for at in state["requests"]
                if datetime.fromisoformat(at) > now - timedelta(hours=1)
            ]
            leases = {
                name: at for name, at in state["leases"].items() if datetime.fromisoformat(at) > now
            }
            if tag in leases:
                return "refresh_in_progress"
            if tag not in tags and len(tags) >= 30:
                return "hashtag_limit"
            if len(requests) + 2 > 12:
                return "rate_limit"
            tags[tag] = now.isoformat()
            leases[tag] = (now + timedelta(minutes=15)).isoformat()
            value = {"tags": tags, "requests": requests + [now.isoformat()] * 2, "leases": leases}
            await session.execute(
                text("""INSERT INTO trend_requests(key,response,expires_at)
                VALUES (:key,CAST(:value AS jsonb),:expires)
                ON CONFLICT(key) DO UPDATE SET response=EXCLUDED.response,
                expires_at=EXCLUDED.expires_at"""),
                {"key": key, "value": json.dumps(value), "expires": now + timedelta(days=8)},
            )
            return "reserved"

    async def purge_fresh(self, now: datetime, namespace: str, *, revoke: bool = False) -> None:
        # Scope by explicit metadata: never run a shared-provider purge.
        async with self.sessions.begin() as session:
            await session.execute(
                text("""DELETE FROM trend_requests
                WHERE response->>'catalog_namespace' IN (:namespace, :manual_namespace)
                AND (expires_at<=:now OR :revoke)"""),
                {
                    "namespace": namespace,
                    "manual_namespace": namespace + ":manual-v1",
                    "now": now,
                    "revoke": revoke,
                },
            )
