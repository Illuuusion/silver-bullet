from __future__ import annotations

import asyncio
import os
from collections.abc import Coroutine
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select

from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.social_content import SqlAlchemyIngestionUnitOfWork
from app.social.application.dtos import (
    ContentItemRecord,
    MetricSnapshotRecord,
    NormalizedContentIngestion,
    NormalizedContentItem,
    NormalizedMetricSnapshot,
    NormalizedSocialAccount,
    ProviderPayloadInput,
    ProviderPayloadRecord,
    SocialAccountRecord,
)
from app.social.application.errors import PersistenceConflictError
from app.social.application.service import PersistNormalizedContent
from app.social.models import ProviderPayload

NOW = datetime(2026, 9, 6, tzinfo=UTC)


class FakeIngestionUnitOfWork:
    social_accounts: FakeSocialAccountRepository
    content_items: FakeContentItemRepository
    provider_payloads: FakeProviderPayloadRepository
    metric_snapshots: FakeMetricSnapshotRepository
    _state: (
        tuple[
            FakeSocialAccountRepository,
            FakeContentItemRepository,
            FakeProviderPayloadRepository,
            FakeMetricSnapshotRepository,
            int,
        ]
        | None
    )

    def __init__(self) -> None:
        self.social_accounts = FakeSocialAccountRepository()
        self.content_items = FakeContentItemRepository()
        self.provider_payloads = FakeProviderPayloadRepository()
        self.metric_snapshots = FakeMetricSnapshotRepository()
        self.commit_count = 0
        self.rollback_count = 0
        self.fail_payload_creation = False
        self._state = None

    async def __aenter__(self) -> FakeIngestionUnitOfWork:
        self._state = deepcopy(
            (
                self.social_accounts,
                self.content_items,
                self.provider_payloads,
                self.metric_snapshots,
                self.commit_count,
            )
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is not None:
            await self.rollback()

    async def commit(self) -> None:
        self.commit_count += 1

    async def rollback(self) -> None:
        rollback_count = self.rollback_count + 1
        if self._state is not None:
            (
                self.social_accounts,
                self.content_items,
                self.provider_payloads,
                self.metric_snapshots,
                self.commit_count,
            ) = deepcopy(self._state)
        self.rollback_count = rollback_count


class FakeSocialAccountRepository:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], SocialAccountRecord] = {}
        self.handles: dict[UUID, str | None] = {}
        self.display_names: dict[UUID, str | None] = {}

    async def find_by_provider_identity(
        self, provider: str, provider_account_id: str
    ) -> SocialAccountRecord | None:
        return self.items.get((provider, provider_account_id))

    async def create(self, data: NormalizedSocialAccount) -> SocialAccountRecord:
        record = SocialAccountRecord(
            id=uuid4(),
            creator_id=data.creator_id,
            provider=data.provider,
            provider_account_id=data.provider_account_id,
        )
        self.items[(data.provider, data.provider_account_id)] = record
        self.handles[record.id] = data.handle
        self.display_names[record.id] = data.display_name
        return record

    async def update(self, account_id: UUID, data: NormalizedSocialAccount) -> SocialAccountRecord:
        record = self.items[(data.provider, data.provider_account_id)]
        assert record.id == account_id
        if data.handle is not None:
            self.handles[account_id] = data.handle
        if data.display_name is not None:
            self.display_names[account_id] = data.display_name
        return record


class FakeContentItemRepository:
    def __init__(self) -> None:
        self.items: dict[tuple[UUID, str], ContentItemRecord] = {}
        self.captions: dict[UUID, str | None] = {}
        self.published_at: dict[UUID, datetime | None] = {}

    async def find_by_provider_identity(
        self, social_account_id: UUID, provider_content_id: str
    ) -> ContentItemRecord | None:
        return self.items.get((social_account_id, provider_content_id))

    async def create(
        self, social_account_id: UUID, provider: str, data: NormalizedContentItem
    ) -> ContentItemRecord:
        record = ContentItemRecord(
            id=uuid4(),
            social_account_id=social_account_id,
            provider_content_id=data.provider_content_id,
        )
        self.items[(social_account_id, data.provider_content_id)] = record
        self.captions[record.id] = data.caption
        self.published_at[record.id] = data.published_at
        return record

    async def update(self, content_item_id: UUID, data: NormalizedContentItem) -> ContentItemRecord:
        record = next(record for record in self.items.values() if record.id == content_item_id)
        if data.caption is not None:
            self.captions[content_item_id] = data.caption
        if self.published_at[content_item_id] is None and data.published_at is not None:
            self.published_at[content_item_id] = data.published_at
        return record


class FakeProviderPayloadRepository:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str, str, str], ProviderPayloadRecord] = {}
        self.owner_ids: dict[UUID, tuple[UUID | None, UUID | None]] = {}
        self.fail_creation = False

    async def find_by_identity(self, data: ProviderPayloadInput) -> ProviderPayloadRecord | None:
        assert data.payload_sha256 is not None
        return self.items.get(
            (data.provider, data.resource_type, data.external_id, data.payload_sha256)
        )

    async def create(
        self,
        data: ProviderPayloadInput,
        social_account_id: UUID | None,
        content_item_id: UUID | None,
    ) -> ProviderPayloadRecord:
        if self.fail_creation:
            raise PersistenceConflictError("simulated payload persistence failure")
        assert data.payload_sha256 is not None
        record = ProviderPayloadRecord(
            id=uuid4(),
            provider=data.provider,
            resource_type=data.resource_type,
            external_id=data.external_id,
            payload_sha256=data.payload_sha256,
        )
        self.items[(data.provider, data.resource_type, data.external_id, data.payload_sha256)] = (
            record
        )
        self.owner_ids[record.id] = (social_account_id, content_item_id)
        return record


class FakeMetricSnapshotRepository:
    def __init__(self) -> None:
        self.items: dict[tuple[UUID, str, datetime], MetricSnapshotRecord] = {}

    async def find_by_observation(
        self, content_item_id: UUID, metric_name: str, observed_at: datetime
    ) -> MetricSnapshotRecord | None:
        return self.items.get((content_item_id, metric_name, observed_at))

    async def create(
        self,
        content_item_id: UUID,
        provider_payload_id: UUID,
        data: NormalizedMetricSnapshot,
    ) -> MetricSnapshotRecord:
        record = MetricSnapshotRecord(
            id=uuid4(),
            content_item_id=content_item_id,
            metric_name=data.metric_name,
            observed_at=data.observed_at,
        )
        self.items[(content_item_id, data.metric_name, data.observed_at)] = record
        return record


def test_persisting_the_same_normalized_content_is_idempotent() -> None:
    unit_of_work = FakeIngestionUnitOfWork()
    service = PersistNormalizedContent(unit_of_work)
    data = normalized_ingestion()

    first = run(service.execute(data))
    second = run(service.execute(data))

    assert first.social_account.id == second.social_account.id
    assert first.content_item.id == second.content_item.id
    assert len(unit_of_work.social_accounts.items) == 1
    assert len(unit_of_work.content_items.items) == 1
    assert len(unit_of_work.metric_snapshots.items) == 1


def test_repeated_upsert_updates_mutable_metadata_without_losing_publication_time() -> None:
    unit_of_work = FakeIngestionUnitOfWork()
    service = PersistNormalizedContent(unit_of_work)
    first = normalized_ingestion()
    result = run(service.execute(first))
    updated = replace(
        first,
        social_account=replace(first.social_account, handle="updated_handle"),
        content_item=replace(first.content_item, caption="Updated caption", published_at=None),
    )

    run(service.execute(updated))

    assert unit_of_work.social_accounts.handles[result.social_account.id] == "updated_handle"
    assert unit_of_work.content_items.captions[result.content_item.id] == "Updated caption"
    assert (
        unit_of_work.content_items.published_at[result.content_item.id]
        == first.content_item.published_at
    )


def test_metric_snapshot_history_is_idempotent_per_observation_time() -> None:
    unit_of_work = FakeIngestionUnitOfWork()
    service = PersistNormalizedContent(unit_of_work)
    first = normalized_ingestion()

    run(service.execute(first))
    run(service.execute(first))
    later = replace(
        first,
        metric_snapshots=(
            replace(first.metric_snapshots[0], observed_at=NOW + timedelta(hours=1)),
        ),
    )
    run(service.execute(later))

    assert len(unit_of_work.metric_snapshots.items) == 2


def test_provider_payloads_are_immutable_and_append_only_by_content_hash() -> None:
    unit_of_work = FakeIngestionUnitOfWork()
    service = PersistNormalizedContent(unit_of_work)
    first = normalized_ingestion()

    run(service.execute(first))
    run(service.execute(first))
    changed = replace(
        first,
        content_payload=replace(first.content_payload, payload={"caption": "new value"}),
    )
    run(service.execute(changed))

    assert len(unit_of_work.provider_payloads.items) == 4


def test_failure_rolls_back_staged_persistence() -> None:
    unit_of_work = FakeIngestionUnitOfWork()
    unit_of_work.provider_payloads.fail_creation = True
    service = PersistNormalizedContent(unit_of_work)

    with pytest.raises(PersistenceConflictError):
        run(service.execute(normalized_ingestion()))

    assert unit_of_work.rollback_count == 1
    assert unit_of_work.commit_count == 0
    assert not unit_of_work.social_accounts.items
    assert not unit_of_work.content_items.items


def test_application_ingestion_code_has_no_instagram_import_or_type() -> None:
    application_directory = Path(__file__).parents[1] / "src" / "app" / "social" / "application"
    application_source = "\n".join(path.read_text() for path in application_directory.glob("*.py"))

    assert "instagram" not in application_source.lower()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_sqlalchemy_persistence_is_idempotent_against_postgres() -> None:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    creator_id = uuid4()
    payload_ids: set[UUID] = set()
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Integration test creator"))
        await session.commit()

    try:
        service = PersistNormalizedContent(SqlAlchemyIngestionUnitOfWork())
        data = normalized_ingestion(creator_id=creator_id)
        first = await service.execute(data)
        second = await service.execute(data)
        async with SessionLocal() as session:
            payload_ids = set(
                (
                    await session.scalars(
                        select(ProviderPayload.id).where(
                            ProviderPayload.social_account_id == first.social_account.id
                        )
                    )
                ).all()
            )

        assert first.social_account.id == second.social_account.id
        assert first.content_item.id == second.content_item.id
        assert len(first.metric_snapshots) == 1
        assert first.metric_snapshots[0].id == second.metric_snapshots[0].id
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
            if payload_ids:
                await session.execute(
                    delete(ProviderPayload).where(ProviderPayload.id.in_(payload_ids))
                )
                await session.commit()
        await engine.dispose()


def normalized_ingestion(*, creator_id: UUID | None = None) -> NormalizedContentIngestion:
    return NormalizedContentIngestion(
        social_account=NormalizedSocialAccount(
            creator_id=creator_id or uuid4(),
            provider="instagram",
            provider_account_id="account-1",
            handle="creator",
            display_name="Creator",
            raw_payload={"account": "original"},
            provider_api_version="v1",
            fetched_at=NOW,
        ),
        account_payload=ProviderPayloadInput(
            provider="instagram",
            resource_type="account",
            external_id="account-1",
            payload={"account": "original"},
            provider_api_version="v1",
            fetched_at=NOW,
        ),
        content_item=NormalizedContentItem(
            provider_content_id="content-1",
            kind="short_video",
            caption="Original caption",
            permalink="https://example.test/content-1",
            published_at=NOW,
            duration_seconds=Decimal("12.5"),
            raw_payload={"content": "original"},
            provider_api_version="v1",
            fetched_at=NOW,
        ),
        content_payload=ProviderPayloadInput(
            provider="instagram",
            resource_type="content",
            external_id="content-1",
            payload={"content": "original"},
            provider_api_version="v1",
            fetched_at=NOW,
        ),
        metric_snapshots=(
            NormalizedMetricSnapshot(
                metric_name="views",
                metric_value=Decimal("100"),
                observed_at=NOW,
                fetched_at=NOW,
                provider_payload=ProviderPayloadInput(
                    provider="instagram",
                    resource_type="metrics",
                    external_id="content-1",
                    payload={"views": 100},
                    provider_api_version="v1",
                    fetched_at=NOW,
                ),
            ),
        ),
    )


def run[T](awaitable: Coroutine[object, object, T]) -> T:
    return asyncio.run(awaitable)
