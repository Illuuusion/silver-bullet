"""Small ports for provider-neutral content metric synchronization."""

from datetime import datetime
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from app.social.application.connection_dtos import ConnectionRecord
from app.social.application.dtos import (
    ContentItemRecord,
    MetricSnapshotRecord,
    NormalizedMetricSnapshot,
    ProviderPayloadInput,
    ProviderPayloadRecord,
    SocialAccountRecord,
)
from app.social.application.metrics_dtos import ContentMetricsResult


class ContentMetricsProvider(Protocol):
    @property
    def provider(self) -> str: ...

    async def get_content_metrics(
        self, access_token: str, provider_content_id: str
    ) -> ContentMetricsResult: ...


class MetricsContentRepository(Protocol):
    async def find_by_id(self, content_item_id: UUID) -> ContentItemRecord | None: ...


class MetricsSocialAccountRepository(Protocol):
    async def find_by_id(self, social_account_id: UUID) -> SocialAccountRecord | None: ...


class MetricsConnectionRepository(Protocol):
    async def find_active_by_social_account(
        self, creator_id: UUID, provider: str, social_account_id: UUID
    ) -> ConnectionRecord | None: ...


class MetricsPayloadRepository(Protocol):
    async def find_by_identity(
        self, data: ProviderPayloadInput
    ) -> ProviderPayloadRecord | None: ...

    async def create(
        self,
        data: ProviderPayloadInput,
        social_account_id: UUID | None,
        content_item_id: UUID | None,
    ) -> ProviderPayloadRecord: ...


class MetricsSnapshotRepository(Protocol):
    async def find_by_observation(
        self, content_item_id: UUID, metric_name: str, observed_at: datetime
    ) -> MetricSnapshotRecord | None: ...

    async def create(
        self, content_item_id: UUID, provider_payload_id: UUID, data: NormalizedMetricSnapshot
    ) -> MetricSnapshotRecord: ...


class MetricsSyncUnitOfWork(Protocol):
    @property
    def content_items(self) -> MetricsContentRepository: ...
    @property
    def social_accounts(self) -> MetricsSocialAccountRepository: ...
    @property
    def connections(self) -> MetricsConnectionRepository: ...
    @property
    def provider_payloads(self) -> MetricsPayloadRepository: ...
    @property
    def metric_snapshots(self) -> MetricsSnapshotRepository: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...
    async def lock_account(self, creator_id: UUID, account_id: UUID) -> None: ...
    async def commit(self) -> None: ...
    async def rollback(self) -> None: ...
