from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from app.infrastructure.oauth_redis import RedisOAuthStateStore
from app.social.application.connection_dtos import OAuthState


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def set(self, key: str, value: str, *, ex: int) -> bool:
        self.values[key] = value
        self.ttls[key] = ex
        return True

    async def getdel(self, key: str) -> str | None:
        return self.values.pop(key, None)

    async def aclose(self) -> None:
        return None


def test_redis_oauth_state_is_prefixed_expiring_and_single_use() -> None:
    client = FakeRedis()
    store = RedisOAuthStateStore(cast(Redis, client))
    now = datetime.now(UTC)
    state = OAuthState(
        value="csrf-value",
        provider="instagram",
        creator_id=uuid4(),
        redirect_uri="http://localhost:8000/callback",
        expires_at=now + timedelta(minutes=10),
    )

    asyncio.run(store.create(state))
    restored = asyncio.run(store.consume(state.value, now=now))

    assert restored == state
    assert client.ttls["creator-strategist:oauth-state:csrf-value"] <= 600
    assert asyncio.run(store.consume(state.value, now=now)) is None


def test_redis_oauth_state_expiration_is_enforced_after_atomic_consume() -> None:
    client = FakeRedis()
    store = RedisOAuthStateStore(cast(Redis, client))
    now = datetime.now(UTC)
    state = OAuthState(
        value="csrf-value",
        provider="instagram",
        creator_id=uuid4(),
        redirect_uri="http://localhost:8000/callback",
        expires_at=now + timedelta(seconds=1),
    )

    asyncio.run(store.create(state))

    assert asyncio.run(store.consume(state.value, now=now + timedelta(seconds=2))) is None
    assert not client.values


@pytest.mark.redis_integration
@pytest.mark.asyncio
async def test_redis_oauth_state_store_consumes_state_against_local_redis() -> None:
    if os.environ.get("RUN_REDIS_INTEGRATION") != "1":
        pytest.skip("set RUN_REDIS_INTEGRATION=1 to run Redis integration tests")

    client = Redis.from_url("redis://localhost:6379/0", decode_responses=True)  # pyright: ignore[reportUnknownMemberType]
    store = RedisOAuthStateStore(client, key_prefix=f"test:oauth-state:{uuid4()}:")
    now = datetime.now(UTC)
    state = OAuthState(
        value="csrf-value",
        provider="instagram",
        creator_id=uuid4(),
        redirect_uri="http://localhost:8000/callback",
        expires_at=now + timedelta(minutes=10),
    )
    try:
        await store.create(state)
        assert await store.consume(state.value, now=now) == state
        assert await store.consume(state.value, now=now) is None
    finally:
        await store.close()


@pytest.mark.redis_integration
@pytest.mark.asyncio
async def test_real_redis_bound_state_concurrency_and_native_expiry() -> None:
    if os.environ.get("RUN_REDIS_INTEGRATION") != "1":
        pytest.skip("set RUN_REDIS_INTEGRATION=1 to run Redis integration tests")
    client = Redis.from_url("redis://localhost:6379/0", decode_responses=True)  # pyright: ignore[reportUnknownMemberType]
    store = RedisOAuthStateStore(client, key_prefix=f"test:bound-state:{uuid4()}:")
    now = datetime.now(UTC)
    state = OAuthState(
        value=str(uuid4()),
        provider="instagram",
        creator_id=uuid4(),
        user_id=uuid4(),
        session_id=uuid4(),
        purpose="connect",
        redirect_uri="https://app.test/callback",
        expires_at=now + timedelta(seconds=1),
    )
    try:
        await store.create(state)
        results = await asyncio.gather(*(store.consume(state.value, now=now) for _ in range(8)))
        assert results.count(state) == 1 and results.count(None) == 7
        await store.create(state)
        await asyncio.sleep(1.1)
        assert await store.consume(state.value, now=datetime.now(UTC)) is None
    finally:
        await store.close()
