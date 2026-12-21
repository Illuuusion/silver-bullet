"""Atomic fixed-window Redis limits; unavailable Redis fails closed."""

from typing import Protocol

from redis.exceptions import RedisError

from app.identity.email import AbuseControlUnavailable

_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return count
"""


class RedisRateClient(Protocol):
    async def eval(self, script: str, numkeys: int, *keys_and_args: str) -> int: ...


class RedisAuthRateLimiter:
    def __init__(self, client: RedisRateClient) -> None:
        self.client = client

    async def allow(self, key: str, limit: int, window_seconds: int) -> bool:
        try:
            count = await self.client.eval(
                _SCRIPT, 1, "superapp:auth-rate:v1:" + key, str(window_seconds)
            )
            return int(count) <= limit
        except (RedisError, OSError, ValueError):
            raise AbuseControlUnavailable from None
