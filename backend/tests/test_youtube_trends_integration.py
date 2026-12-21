"""Real PostgreSQL concurrency/retention; synthetic provider HTTP only."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from alembic import command
from sqlalchemy import text

from app.infrastructure.persistence.trends import SqlTrendStore
from app.infrastructure.youtube_trends import YouTubeTrendProvider, parse_video
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from youtube_fixtures import transport, video

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
NOW = datetime(2026, 11, 6, 12, tzinfo=UTC)


async def test_project_budget_and_claims_are_atomic_across_instances(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db

    async def reserve() -> bool:
        return await SqlTrendStore(db.sessions).reserve("search", NOW, 40)

    assert sum(await asyncio.gather(*(reserve() for _ in range(80)))) == 40
    store = SqlTrendStore(db.sessions)
    claims = await asyncio.gather(
        *(
            SqlTrendStore(db.sessions).claim("a" * 64, NOW, NOW + timedelta(hours=6))
            for _ in range(20)
        )
    )
    assert sum(claims) == 1
    assert await store.reserve("search", NOW + timedelta(days=1), 40)
    assert await store.reserve("details", NOW, 520)
    retry_at = NOW + timedelta(days=1)
    await store.set_state("quota_exceeded", retry_at=retry_at)
    # A concurrently finishing cached read or transient failure cannot reopen the circuit.
    await store.set_state("ready", success=NOW)
    await store.set_state("unavailable", retry_at=NOW + timedelta(minutes=5))
    assert (await store.state())["status"] == "quota_exceeded"
    assert (await store.state())["retry_at"] == retry_at
    await store.set_state("ready", success=retry_at)
    assert (await store.state())["status"] == "ready"


async def test_restart_cache_deletion_fence_and_expiry(
    isolated_migration_db: MigrationDatabase,
) -> None:
    store = SqlTrendStore(isolated_migration_db.sessions)
    calls: list[httpx.Request] = []
    provider = YouTubeTrendProvider(store, synthetic=True, transport=transport(NOW, calls))
    assert await provider.collect(NOW, profiles=(0,)) == "ready"
    assert len(calls) == 2
    restarted = YouTubeTrendProvider(
        SqlTrendStore(isolated_migration_db.sessions),
        synthetic=True,
        transport=transport(NOW, calls),
    )
    assert await restarted.collect(NOW + timedelta(minutes=1), profiles=(0,)) == "ready"
    assert len(calls) == 2 and len(await restarted.discover(NOW)) == 1
    original = (await store.items(NOW))[0]
    missing_at = NOW + timedelta(hours=2)
    await store.put((), (original.source_id,), missing_at)
    await store.put((original,), ())
    assert not await store.items(missing_at)  # A delayed old result cannot resurrect it.
    raw = video(0, NOW)
    fresh = parse_video(raw, missing_at + timedelta(seconds=1), ("work",))
    assert fresh
    await store.put((fresh,), ())
    assert (await store.items(missing_at))[0].topic_ids == ("work",)
    await store.purge(missing_at + timedelta(days=1, seconds=1))
    assert not await store.items(missing_at + timedelta(days=1, seconds=1))
    async with isolated_migration_db.sessions() as session:
        for table in ("trend_items", "trend_requests", "trend_tombstones"):
            assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 0


async def test_additive_migration_roundtrip(isolated_migration_db: MigrationDatabase) -> None:
    db = isolated_migration_db
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0062")
        command.upgrade(alembic_config(), "head")
    async with db.sessions() as session:
        assert await session.scalar(text("SELECT count(*) FROM trend_items")) == 0


async def test_collection_dedup_and_missing_ids_delete_cached_metadata(
    isolated_migration_db: MigrationDatabase,
) -> None:
    store = SqlTrendStore(isolated_migration_db.sessions)
    calls: list[httpx.Request] = []
    provider = YouTubeTrendProvider(store, synthetic=True, transport=transport(NOW, calls))
    assert await provider.collect(NOW) == "ready"
    assert len(await store.items(NOW)) == 10
    provider.transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"items": []}))
    await provider.details(("SBdemo00000",), {}, NOW + timedelta(hours=2))
    assert "SBdemo00000" not in {item.source_id for item in await store.items(NOW)}
    async with isolated_migration_db.sessions() as session:
        assert (
            await session.scalar(
                text("""SELECT count(*) FROM trend_requests
            WHERE response::text LIKE '%SBdemo00000%'""")
            )
            == 0
        )
