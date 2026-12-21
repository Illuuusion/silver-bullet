"""Provider-neutral DTOs for content performance observations."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from app.social.application.dtos import MetricSnapshotRecord


@dataclass(frozen=True, kw_only=True)
class ProviderMetricObservation:
    metric_name: str
    metric_value: Decimal
    observed_at: datetime


@dataclass(frozen=True, kw_only=True)
class ContentMetricsResult:
    observations: tuple[ProviderMetricObservation, ...]
    raw_payload: dict[str, object]
    provider_api_version: str | None
    fetched_at: datetime


@dataclass(frozen=True, kw_only=True)
class SyncContentMetricsInput:
    creator_id: UUID
    content_item_id: UUID


@dataclass(frozen=True, kw_only=True)
class SyncContentMetricsResult:
    content_item_id: UUID
    observed_at: datetime
    metrics: tuple[MetricSnapshotRecord, ...]
