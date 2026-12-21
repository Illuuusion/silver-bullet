import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text

from app.content.models import (
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
)
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.persistence.social_content import SqlAlchemyContentMediaReferenceRepository
from app.social.models import SocialAccount, SocialPlatform
from app.workflows.media_outbox import MEDIA_ACQUISITION_REQUESTED

NOW = datetime(2026, 9, 21, tzinfo=UTC)


@pytest_asyncio.fixture
async def provider_media_item() -> AsyncIterator[UUID]:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    creator_id, account_id, content_item_id = uuid4(), uuid4(), uuid4()
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Provider media reference integration"))
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=NOW,
            )
        )
        await session.flush()
        session.add(
            ContentItem(
                id=content_item_id,
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(content_item_id),
                kind=ContentKind.SHORT_VIDEO,
                raw_payload={},
                fetched_at=NOW,
            )
        )
        await session.commit()
    try:
        yield content_item_id
    finally:
        async with SessionLocal() as session:
            asset_ids = (
                await session.scalars(
                    select(ContentMediaAsset.id).where(
                        ContentMediaAsset.content_item_id == content_item_id
                    )
                )
            ).all()
            if asset_ids:
                await session.execute(
                    delete(OutboxEvent).where(OutboxEvent.aggregate_id.in_(asset_ids))
                )
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


async def concurrent_reference_upsert(
    content_item_id: UUID, source_url: str, acquired: asyncio.Event, release: asyncio.Event
) -> None:
    async with SessionLocal() as session:
        await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
            content_item_id, "video", source_url
        )
        acquired.set()
        await release.wait()
        await session.commit()


async def video_assets(content_item_id: UUID) -> list[ContentMediaAsset]:
    async with SessionLocal() as session:
        return list(
            (
                await session.scalars(
                    select(ContentMediaAsset)
                    .where(
                        ContentMediaAsset.content_item_id == content_item_id,
                        ContentMediaAsset.media_kind == ContentMediaKind.VIDEO,
                    )
                    .order_by(ContentMediaAsset.id)
                )
            ).all()
        )


async def seed_reference(
    content_item_id: UUID, *, stored: bool = False
) -> UUID:
    asset_id = uuid4()
    async with SessionLocal() as session:
        session.add(
            ContentMediaAsset(
                id=asset_id,
                content_item_id=content_item_id,
                source_url="https://cdn.example/a",
                source_revision=1,
                acquisition_state=(
                    ContentMediaAcquisitionState.STORED
                    if stored
                    else ContentMediaAcquisitionState.REFERENCED
                ),
                media_kind=ContentMediaKind.VIDEO,
                storage_key="content/existing" if stored else None,
                content_type="video/mp4" if stored else None,
                byte_size=1 if stored else None,
                sha256="a" * 64 if stored else None,
            )
        )
        await session.commit()
    return asset_id


async def acquisition_intents(asset_id: UUID) -> list[OutboxEvent]:
    async with SessionLocal() as session:
        return list(
            (
                await session.scalars(
                    select(OutboxEvent).where(
                        OutboxEvent.aggregate_id == asset_id,
                        OutboxEvent.event_type == MEDIA_ACQUISITION_REQUESTED,
                    )
                )
            ).all()
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_unchanged_legacy_reference_repairs_one_intent(
    provider_media_item: UUID,
) -> None:
    asset_id = await seed_reference(provider_media_item)
    for _ in range(2):
        async with SessionLocal() as session:
            await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
                provider_media_item, "video", "https://cdn.example/a"
            )
            await session.commit()
        assets = await video_assets(provider_media_item)
        assert len(assets) == 1
        assert assets[0].source_revision == 1
        intents = await acquisition_intents(asset_id)
        assert len(intents) == 1
        assert intents[0].deduplication_key == f"media-acquisition:{asset_id}:r1"


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["pending", "claimed", "retry", "parked", "dispatched"])
async def test_unchanged_reference_retains_existing_intent_in_every_state(
    provider_media_item: UUID, state: str
) -> None:
    asset_id = await seed_reference(provider_media_item)
    intent_id = uuid4()
    async with SessionLocal() as session:
        session.add(
            OutboxEvent(
                id=intent_id,
                event_type=MEDIA_ACQUISITION_REQUESTED,
                aggregate_id=asset_id,
                payload={"asset_id": str(asset_id), "source_revision": 1},
                deduplication_key=f"media-acquisition:{asset_id}:r1",
                claimed_until=NOW + timedelta(days=7) if state == "claimed" else None,
                claim_token=uuid4() if state == "claimed" else None,
                available_at=(
                    datetime(9999, 1, 1, tzinfo=UTC)
                    if state == "parked"
                    else NOW + timedelta(days=7) if state == "retry" else NOW
                ),
                last_error=(
                    "permanent:invalid_media_payload"
                    if state == "parked"
                    else "dispatch_failed:RuntimeError" if state == "retry" else None
                ),
                dispatched_at=NOW if state == "dispatched" else None,
            )
        )
        await session.commit()
    async with SessionLocal() as session:
        await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
            provider_media_item, "video", "https://cdn.example/a"
        )
        await session.commit()
    intents = await acquisition_intents(asset_id)
    assert len(intents) == 1
    assert intents[0].id == intent_id
    assert (await video_assets(provider_media_item))[0].source_revision == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_repaired_reference_rotates_a_to_b_to_a_with_distinct_intents(
    provider_media_item: UUID,
) -> None:
    asset_id = await seed_reference(provider_media_item)
    for source in ("a", "b", "a"):
        async with SessionLocal() as session:
            await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
                provider_media_item, "video", f"https://cdn.example/{source}"
            )
            await session.commit()
    asset = (await video_assets(provider_media_item))[0]
    assert asset.id == asset_id
    assert asset.source_url == "https://cdn.example/a"
    assert asset.source_revision == 3
    assert {intent.deduplication_key for intent in await acquisition_intents(asset_id)} == {
        f"media-acquisition:{asset_id}:r{revision}" for revision in (1, 2, 3)
    }


@pytest.mark.integration
@pytest.mark.asyncio
async def test_stored_reference_sync_creates_no_acquisition_intent(
    provider_media_item: UUID,
) -> None:
    asset_id = await seed_reference(provider_media_item, stored=True)
    for source in ("a", "b"):
        async with SessionLocal() as session:
            await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
                provider_media_item, "video", f"https://cdn.example/{source}"
            )
            await session.commit()
    asset = (await video_assets(provider_media_item))[0]
    assert asset.source_url == "https://cdn.example/a"
    assert asset.source_revision == 1
    assert await acquisition_intents(asset_id) == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_unchanged_reference_repair_rolls_back_with_provider_sync(
    provider_media_item: UUID,
) -> None:
    asset_id = await seed_reference(provider_media_item)
    async with SessionLocal() as session:
        repository = SqlAlchemyContentMediaReferenceRepository(session)
        await repository.upsert_reference(
            provider_media_item, "video", "https://cdn.example/a"
        )
        await repository.upsert_reference(provider_media_item, "video", "https://cdn.example/b")
        await session.rollback()
    assert await acquisition_intents(asset_id) == []
    asset = (await video_assets(provider_media_item))[0]
    assert asset.source_url == "https://cdn.example/a"
    assert asset.source_revision == 1


async def wait_for_advisory_lock_wait(backend_pid: int) -> None:
    for _ in range(100):
        async with SessionLocal() as session:
            waiting = await session.scalar(
                text(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM pg_locks "
                    "WHERE pid = :backend_pid AND locktype = 'advisory' AND NOT granted"
                    ")"
                ),
                {"backend_pid": backend_pid},
            )
        if waiting:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("transaction did not wait on a PostgreSQL advisory lock")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_concurrent_rotated_provider_references_serialize_to_one_row(
    provider_media_item: UUID,
) -> None:
    first_acquired, second_connected, second_completed, release_first = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    first = asyncio.create_task(
        concurrent_reference_upsert(
            provider_media_item, "https://cdn.example/a", first_acquired, release_first
        )
    )
    await first_acquired.wait()

    second_backend_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def second() -> None:
        async with SessionLocal() as session:
            backend_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(backend_pid, int)
            second_backend_pid.set_result(backend_pid)
            second_connected.set()
            await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
                provider_media_item, "video", "https://cdn.example/b"
            )
            second_completed.set()
            await session.commit()

    second_task = asyncio.create_task(second())
    await second_connected.wait()
    await wait_for_advisory_lock_wait(await second_backend_pid)
    assert not second_completed.is_set()
    release_first.set()
    await asyncio.gather(first, second_task)

    assets = await video_assets(provider_media_item)
    assert len(assets) == 1
    assert assets[0].acquisition_state == ContentMediaAcquisitionState.REFERENCED
    assert assets[0].source_url == "https://cdn.example/b"
    assert assets[0].source_revision == 2
    async with SessionLocal() as session:
        intents = (
            await session.scalars(
                select(OutboxEvent).where(
                    OutboxEvent.aggregate_id == assets[0].id,
                    OutboxEvent.event_type == MEDIA_ACQUISITION_REQUESTED,
                )
            )
        ).all()
    assert sorted(cast(int, intent.payload["source_revision"]) for intent in intents) == [1, 2]
    assert all(intent.payload["asset_id"] == str(assets[0].id) for intent in intents)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rolled_back_reference_has_no_acquisition_intent(provider_media_item: UUID) -> None:
    async with SessionLocal() as session:
        await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
            provider_media_item, "video", "https://cdn.example/rollback"
        )
        asset_id = await session.scalar(
            select(ContentMediaAsset.id).where(
                ContentMediaAsset.content_item_id == provider_media_item
            )
        )
        assert asset_id is not None
        await session.rollback()
    assert await video_assets(provider_media_item) == []
    async with SessionLocal() as session:
        intent = await session.scalar(
            select(OutboxEvent.id).where(OutboxEvent.aggregate_id == asset_id)
        )
    assert intent is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_opposite_page_slot_orders_complete_without_deadlock(
    provider_media_item: UUID,
) -> None:
    second_content_item_id = uuid4()
    async with SessionLocal() as session:
        content_item = await session.get(ContentItem, provider_media_item)
        assert content_item is not None
        session.add(
            ContentItem(
                id=second_content_item_id,
                social_account_id=content_item.social_account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(second_content_item_id),
                kind=ContentKind.SHORT_VIDEO,
                raw_payload={},
                fetched_at=NOW,
            )
        )
        await session.commit()

    first_acquired, second_connected, release_first = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    async def persist_page(
        references: tuple[tuple[UUID, str], ...], acquired: asyncio.Event | None
    ) -> None:
        async with SessionLocal() as session:
            repository = SqlAlchemyContentMediaReferenceRepository(session)
            await repository.acquire_reference_slots(
                (content_item_id, "video") for content_item_id, _ in references
            )
            if acquired is not None:
                acquired.set()
            for content_item_id, source_url in references:
                await repository.upsert_reference(
                    content_item_id, "video", source_url, slot_lock_held=True
                )
            await release_first.wait()
            await session.commit()

    first = asyncio.create_task(
        persist_page(
            (
                (provider_media_item, "https://cdn.example/a-1"),
                (second_content_item_id, "https://cdn.example/a-2"),
            ),
            first_acquired,
        )
    )
    await first_acquired.wait()

    second_backend_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def persist_opposite_page() -> None:
        async with SessionLocal() as session:
            repository = SqlAlchemyContentMediaReferenceRepository(session)
            backend_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(backend_pid, int)
            second_backend_pid.set_result(backend_pid)
            second_connected.set()
            references = (
                (second_content_item_id, "https://cdn.example/b-2"),
                (provider_media_item, "https://cdn.example/b-1"),
            )
            await repository.acquire_reference_slots(
                (content_item_id, "video") for content_item_id, _ in references
            )
            for content_item_id, source_url in references:
                await repository.upsert_reference(
                    content_item_id, "video", source_url, slot_lock_held=True
                )
            await release_first.wait()
            await session.commit()

    second = asyncio.create_task(persist_opposite_page())
    await second_connected.wait()
    await wait_for_advisory_lock_wait(await second_backend_pid)
    release_first.set()
    await asyncio.wait_for(asyncio.gather(first, second), timeout=5)

    first_assets = await video_assets(provider_media_item)
    second_assets = await video_assets(second_content_item_id)
    assert len(first_assets) == len(second_assets) == 1
    assert first_assets[0].source_url == "https://cdn.example/b-1"
    assert second_assets[0].source_url == "https://cdn.example/b-2"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_concurrent_provider_sync_preserves_stored_provenance(
    provider_media_item: UUID,
) -> None:
    asset_id = uuid4()
    async with SessionLocal() as session:
        session.add(
            ContentMediaAsset(
                id=asset_id,
                content_item_id=provider_media_item,
                source_url="https://cdn.example/a",
                acquisition_state=ContentMediaAcquisitionState.STORED,
                storage_key="content/stored/source",
                media_kind=ContentMediaKind.VIDEO,
                content_type="video/mp4",
                byte_size=1,
                sha256="a" * 64,
            )
        )
        await session.commit()

    acquired, release = asyncio.Event(), asyncio.Event()
    first = asyncio.create_task(
        concurrent_reference_upsert(provider_media_item, "https://cdn.example/b", acquired, release)
    )
    await acquired.wait()
    second = asyncio.create_task(
        concurrent_reference_upsert(
            provider_media_item, "https://cdn.example/c", asyncio.Event(), release
        )
    )
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second)

    assets = await video_assets(provider_media_item)
    assert len(assets) == 1
    assert assets[0].id == asset_id
    assert assets[0].acquisition_state == ContentMediaAcquisitionState.STORED
    assert assets[0].source_url == "https://cdn.example/a"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rollback_releases_provider_media_slot_lock(provider_media_item: UUID) -> None:
    async with SessionLocal() as session:
        repository = SqlAlchemyContentMediaReferenceRepository(session)
        await repository.upsert_reference(provider_media_item, "video", "https://cdn.example/a")
        await session.rollback()

    async with SessionLocal() as session:
        await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
            provider_media_item, "video", "https://cdn.example/b"
        )
        await session.commit()

    assets = await video_assets(provider_media_item)
    assert len(assets) == 1
    assert assets[0].source_url == "https://cdn.example/b"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_provider_reference_slot_allows_other_media_kinds(provider_media_item: UUID) -> None:
    async with SessionLocal() as session:
        session.add(
            ContentMediaAsset(
                content_item_id=provider_media_item,
                source_url="https://cdn.example/thumbnail",
                acquisition_state=ContentMediaAcquisitionState.REFERENCED,
                media_kind=ContentMediaKind.IMAGE,
            )
        )
        await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
            provider_media_item, "video", "https://cdn.example/video"
        )
        await session.commit()

    async with SessionLocal() as session:
        kinds = set(
            (
                await session.scalars(
                    select(ContentMediaAsset.media_kind).where(
                        ContentMediaAsset.content_item_id == provider_media_item
                    )
                )
            ).all()
        )
    assert kinds == {ContentMediaKind.IMAGE, ContentMediaKind.VIDEO}
