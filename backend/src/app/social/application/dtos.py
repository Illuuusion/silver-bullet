from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID


@dataclass(frozen=True, kw_only=True)
class NormalizedSocialAccount:
    creator_id: UUID
    provider: str
    provider_account_id: str
    handle: str | None
    display_name: str | None
    raw_payload: dict[str, object]
    provider_api_version: str | None
    fetched_at: datetime
    account_type: str | None = None
    identifier_namespace: str = "provider-account"


@dataclass(frozen=True, kw_only=True)
class NormalizedContentItem:
    provider_content_id: str
    kind: str
    caption: str | None
    permalink: str | None
    published_at: datetime | None
    duration_seconds: Decimal | None
    raw_payload: dict[str, object]
    provider_api_version: str | None
    fetched_at: datetime


@dataclass(frozen=True, kw_only=True)
class ProviderPayloadInput:
    provider: str
    resource_type: str
    external_id: str
    payload: dict[str, object]
    provider_api_version: str | None
    fetched_at: datetime
    payload_sha256: str | None = None


@dataclass(frozen=True, kw_only=True)
class NormalizedMetricSnapshot:
    metric_name: str
    metric_value: Decimal
    observed_at: datetime
    fetched_at: datetime
    provider_payload: ProviderPayloadInput


@dataclass(frozen=True, kw_only=True)
class NormalizedContentIngestion:
    social_account: NormalizedSocialAccount
    account_payload: ProviderPayloadInput
    content_item: NormalizedContentItem
    content_payload: ProviderPayloadInput
    metric_snapshots: tuple[NormalizedMetricSnapshot, ...]


@dataclass(frozen=True, kw_only=True)
class SocialAccountRecord:
    id: UUID
    creator_id: UUID
    provider: str
    provider_account_id: str
    identifier_namespace: str = "provider-account"


@dataclass(frozen=True, kw_only=True)
class ContentItemRecord:
    id: UUID
    social_account_id: UUID
    provider_content_id: str


@dataclass(frozen=True, kw_only=True)
class ProviderPayloadRecord:
    id: UUID
    provider: str
    resource_type: str
    external_id: str
    payload_sha256: str


@dataclass(frozen=True, kw_only=True)
class MetricSnapshotRecord:
    id: UUID
    content_item_id: UUID
    metric_name: str
    observed_at: datetime


@dataclass(frozen=True, kw_only=True)
class PersistenceResult:
    social_account: SocialAccountRecord
    content_item: ContentItemRecord
    account_payload: ProviderPayloadRecord
    content_payload: ProviderPayloadRecord
    metric_snapshots: tuple[MetricSnapshotRecord, ...]
