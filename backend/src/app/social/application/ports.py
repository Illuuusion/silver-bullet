from datetime import datetime
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from app.social.application.dtos import (
    ContentItemRecord,
    MetricSnapshotRecord,
    NormalizedContentItem,
    NormalizedMetricSnapshot,
    NormalizedSocialAccount,
    ProviderPayloadInput,
    ProviderPayloadRecord,
    SocialAccountRecord,
)


class SocialAccountRepository(Protocol):
    async def find_by_provider_identity(
        self, provider: str, provider_account_id: str
    ) -> SocialAccountRecord | None: ...

    async def create(self, data: NormalizedSocialAccount) -> SocialAccountRecord: ...

    async def update(
        self, account_id: UUID, data: NormalizedSocialAccount
    ) -> SocialAccountRecord: ...


class ContentItemRepository(Protocol):
    async def find_by_provider_identity(
        self, social_account_id: UUID, provider_content_id: str
    ) -> ContentItemRecord | None: ...

    async def create(
        self, social_account_id: UUID, provider: str, data: NormalizedContentItem
    ) -> ContentItemRecord: ...

    async def update(
        self, content_item_id: UUID, data: NormalizedContentItem
    ) -> ContentItemRecord: ...


class ProviderPayloadRepository(Protocol):
    async def find_by_identity(
        self, data: ProviderPayloadInput
    ) -> ProviderPayloadRecord | None: ...

    async def create(
        self,
        data: ProviderPayloadInput,
        social_account_id: UUID | None,
        content_item_id: UUID | None,
    ) -> ProviderPayloadRecord: ...


class MetricSnapshotRepository(Protocol):
    async def find_by_observation(
        self, content_item_id: UUID, metric_name: str, observed_at: datetime
    ) -> MetricSnapshotRecord | None: ...

    async def create(
        self,
        content_item_id: UUID,
        provider_payload_id: UUID,
        data: NormalizedMetricSnapshot,
    ) -> MetricSnapshotRecord: ...


class IngestionUnitOfWork(Protocol):
    @property
    def social_accounts(self) -> SocialAccountRepository: ...

    @property
    def content_items(self) -> ContentItemRepository: ...

    @property
    def provider_payloads(self) -> ProviderPayloadRepository: ...

    @property
    def metric_snapshots(self) -> MetricSnapshotRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...
