"""PostgreSQL public cache, atomic project-wide budget and request coalescing.

All processes using the Google project must share this ledger. Reservations commit
before HTTP: a lost response consumes budget rather than risking overspend.
"""

import json
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.trends.contracts import TrendItem


class SqlTrendStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def items(self, now: datetime) -> tuple[TrendItem, ...]:
        async with self.sessions() as session:
            rows = await session.execute(
                text("""SELECT payload FROM trend_items
                WHERE platform='youtube' AND expires_at>:now
                ORDER BY fetched_at DESC, source_id LIMIT 2000"""),
                {"now": now},
            )
            return tuple(TrendItem.model_validate(row[0]) for row in rows)

    async def put(
        self,
        items: tuple[TrendItem, ...],
        missing: tuple[str, ...],
        observed_at: datetime | None = None,
    ) -> None:
        async with self.sessions.begin() as session:
            # Short catalog mutation lock also serializes eviction and deletion fences.
            await session.execute(text("SELECT pg_advisory_xact_lock(630053)"))
            for source_id in missing:
                if observed_at is None:
                    raise ValueError("Missing observation time")
                await session.execute(
                    text("""INSERT INTO trend_tombstones
                    (source_id,observed_at,expires_at) VALUES (:id,:at,:expires)
                    ON CONFLICT(source_id) DO UPDATE SET
                    observed_at=GREATEST(trend_tombstones.observed_at,EXCLUDED.observed_at),
                    expires_at=GREATEST(trend_tombstones.expires_at,EXCLUDED.expires_at)"""),
                    {
                        "id": source_id,
                        "at": observed_at,
                        "expires": observed_at + timedelta(hours=6),
                    },
                )
                await session.execute(
                    text("""DELETE FROM trend_items
                    WHERE platform='youtube' AND source_id=:id AND fetched_at<=:at"""),
                    {"id": source_id, "at": observed_at},
                )
                # Remove cached metadata and search references without releasing claims.
                await session.execute(
                    text("""UPDATE trend_requests SET response=NULL
                    WHERE EXISTS (SELECT 1 FROM jsonb_array_elements(response->'body'->'items') x
                        WHERE x->>'id'=:id OR x->'id'->>'videoId'=:id)"""),
                    {"id": source_id},
                )
            for item in items:
                previous = await session.scalar(
                    text("""SELECT payload FROM trend_items
                    WHERE platform='youtube' AND source_id=:id"""),
                    {"id": item.source_id},
                )
                if previous:
                    item = item.model_copy(
                        update={
                            "topic_ids": tuple(
                                sorted(
                                    {
                                        *previous.get("topic_ids", []),
                                        *item.topic_ids,
                                    }
                                )
                            )
                        }
                    )
                await session.execute(
                    text("""INSERT INTO trend_items
                    (platform,source_id,payload,fetched_at,expires_at)
                    SELECT 'youtube',CAST(:id AS varchar(128)),CAST(:payload AS jsonb),
                        CAST(:at AS timestamptz),CAST(:expires AS timestamptz)
                    WHERE NOT EXISTS (SELECT 1 FROM trend_tombstones
                        WHERE source_id=:id AND observed_at>=:at)
                    ON CONFLICT(platform,source_id) DO UPDATE SET
                    payload=EXCLUDED.payload,fetched_at=EXCLUDED.fetched_at,
                    expires_at=EXCLUDED.expires_at
                    WHERE trend_items.fetched_at<=EXCLUDED.fetched_at"""),
                    {
                        "id": item.source_id,
                        "payload": item.model_dump_json(),
                        "at": item.updated_at,
                        "expires": item.rights.expires_at,
                    },
                )
            # Hard bound independent of the number of query profiles ever used.
            await session.execute(
                text("""DELETE FROM trend_items WHERE platform='youtube'
                AND source_id IN (SELECT source_id FROM trend_items WHERE platform='youtube'
                ORDER BY fetched_at DESC,source_id OFFSET 2000)""")
            )

    async def purge(self, now: datetime) -> None:
        async with self.sessions.begin() as session:
            await session.execute(
                text("DELETE FROM trend_tombstones WHERE expires_at<=:at"), {"at": now}
            )
            await session.execute(
                text("DELETE FROM trend_items WHERE expires_at<=:at"), {"at": now}
            )
            await session.execute(
                text("DELETE FROM trend_requests WHERE expires_at<=:at"), {"at": now}
            )
            await session.execute(
                text("DELETE FROM trend_quota WHERE day<:day"),
                {
                    "day": (now - timedelta(days=30)).date(),
                },
            )
            await session.execute(
                text("""DELETE FROM trend_collection_intents
                WHERE dispatched AND created_at<:at"""),
                {"at": now - timedelta(days=7)},
            )

    async def state(self) -> dict[str, Any]:
        async with self.sessions() as session:
            row = (
                (
                    await session.execute(
                        text("""SELECT status,last_success_at,retry_at
                FROM trend_provider_state WHERE provider='youtube-data-v3'""")
                    )
                )
                .mappings()
                .first()
            )
            return dict(row) if row else {"status": "empty"}

    async def set_state(
        self, status: str, *, retry_at: datetime | None = None, success: datetime | None = None
    ) -> None:
        async with self.sessions.begin() as session:
            await session.execute(
                text("""INSERT INTO trend_provider_state
                (provider,status,last_success_at,retry_at)
                VALUES ('youtube-data-v3',:status,:success,:retry)
                ON CONFLICT(provider) DO UPDATE SET status=EXCLUDED.status,
                retry_at=EXCLUDED.retry_at,
                last_success_at=GREATEST(EXCLUDED.last_success_at,
                    trend_provider_state.last_success_at)
                WHERE trend_provider_state.retry_at IS NULL
                    OR trend_provider_state.retry_at<=EXCLUDED.last_success_at
                    OR EXCLUDED.retry_at>=trend_provider_state.retry_at"""),
                {
                    "status": status,
                    "success": success,
                    "retry": retry_at,
                },
            )

    async def claim(self, key: str, now: datetime, expires: datetime) -> bool:
        async with self.sessions.begin() as session:
            result = await session.execute(
                text("""INSERT INTO trend_requests(key,expires_at)
                VALUES (:key,:expires) ON CONFLICT(key) DO UPDATE SET
                expires_at=EXCLUDED.expires_at,response=NULL
                WHERE trend_requests.expires_at<=:now RETURNING key"""),
                {
                    "key": key,
                    "expires": expires,
                    "now": now,
                },
            )
            return result.first() is not None

    async def response(self, key: str, now: datetime) -> dict[str, Any] | None:
        async with self.sessions() as session:
            return await session.scalar(
                text("""SELECT response FROM trend_requests
                WHERE key=:key AND expires_at>:now"""),
                {"key": key, "now": now},
            )

    async def complete(self, key: str, response: dict[str, Any]) -> None:
        async with self.sessions.begin() as session:
            await session.execute(text("SELECT pg_advisory_xact_lock(630053)"))
            await session.execute(
                text("""UPDATE trend_requests SET response=CAST(:body AS jsonb)
                WHERE key=:key AND NOT EXISTS (
                    SELECT 1 FROM jsonb_array_elements(CAST(:body AS jsonb)->'body'->'items') x
                    JOIN trend_tombstones t ON (x->>'id'=t.source_id
                        OR x->'id'->>'videoId'=t.source_id)
                    WHERE t.observed_at>=CAST(:at AS timestamptz))"""),
                {
                    "key": key,
                    "body": json.dumps(response),
                    "at": datetime.fromisoformat(response["at"]),
                },
            )

    async def reserve(self, bucket: str, now: datetime, limit: int) -> bool:
        async with self.sessions.begin() as session:
            result = await session.execute(
                text("""INSERT INTO trend_quota(day,bucket,used)
                VALUES (:day,:bucket,1) ON CONFLICT(day,bucket) DO UPDATE
                SET used=trend_quota.used+1 WHERE trend_quota.used<:limit RETURNING used"""),
                {
                    "day": now.astimezone(ZoneInfo("America/Los_Angeles")).date(),
                    "bucket": bucket,
                    "limit": limit,
                },
            )
            return result.first() is not None
