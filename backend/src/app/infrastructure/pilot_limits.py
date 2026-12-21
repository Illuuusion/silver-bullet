"""Bounded PostgreSQL fixed-window counters. No IP/header or subject is persisted."""

import hashlib
import hmac
import time
from typing import cast

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.infrastructure.database import SessionLocal


class PilotLimits:
    def __init__(self, key: str, sessions: async_sessionmaker[AsyncSession] | None = None) -> None:
        self.key = key.encode()
        self.sessions = sessions or SessionLocal

    async def allow(self, category: str, identity: str, maximum: int, seconds: int) -> bool:
        # Fixed key per identity; old windows are overwritten rather than appended.
        key = hmac.new(self.key, f"{category}\0{identity}".encode(), hashlib.sha256).hexdigest()
        bucket_window = int(time.time()) // seconds
        if get_settings().read_only_enabled:
            # Admission still fails closed. Ephemeral counters never touch the dataset.
            client = Redis.from_url(  # pyright: ignore[reportUnknownMemberType]
                get_settings().redis_url, socket_timeout=2, socket_connect_timeout=2
            )
            try:
                redis_count = cast(
                    object,
                    await client.execute_command(  # pyright: ignore[reportUnknownMemberType]
                        "EVAL",
                        "local n=redis.call('INCR',KEYS[1]); "
                        "if n==1 then redis.call('EXPIRE',KEYS[1],ARGV[1]) end; return n",
                        1,
                        f"creator-strategist:read-only:{key}:{bucket_window}",
                        seconds * 2,
                    ),
                )
                if not isinstance(redis_count, int):
                    raise RuntimeError("Rate limit unavailable")
                return redis_count <= maximum
            finally:
                await client.aclose()
        async with self.sessions.begin() as session:
            count = await session.scalar(
                text("""INSERT INTO pilot_rate_buckets(key, bucket_window, count)
                VALUES (:key, :bucket_window, 1) ON CONFLICT (key) DO UPDATE SET
                count = CASE WHEN pilot_rate_buckets.bucket_window = :bucket_window
                    THEN least(pilot_rate_buckets.count + 1, :cap) ELSE 1 END,
                bucket_window = :bucket_window RETURNING count"""),
                dict(key=key, bucket_window=bucket_window, cap=maximum + 1),
            )
        return count is not None and count <= maximum
