"""Provider-neutral DTOs for bounded social-account content listing."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from app.social.application.dtos import ContentItemRecord
from app.social.application.metrics_dtos import ProviderMetricObservation


@dataclass(frozen=True, kw_only=True)
class ProviderContentItem:
    provider: str
    provider_account_id: str
    provider_content_id: str
    kind: str
    caption: str | None
    permalink: str | None
    published_at: datetime | None
    duration_seconds: Decimal | None
    raw_payload: dict[str, object]
    provider_api_version: str | None
    fetched_at: datetime
    media_url: str | None = None
    thumbnail_url: str | None = None
    metrics_error: str | None = None
    current_metrics: tuple[ProviderMetricObservation, ...] = ()


@dataclass(frozen=True, kw_only=True)
class ContentPage:
    items: tuple[ProviderContentItem, ...]
    next_cursor: str | None
    skipped_count: int = 0
    rate_limited: bool = False
    retry_after: float | None = None

    @property
    def has_more(self) -> bool:
        return self.next_cursor is not None


@dataclass(frozen=True, kw_only=True)
class ListAndPersistSocialAccountContentPageInput:
    creator_id: UUID
    social_account_id: UUID
    cursor: str | None = None
    page_size: int | None = None


@dataclass(frozen=True, kw_only=True)
class ContentPagePersistenceResult:
    content_items: tuple[ContentItemRecord, ...]
    next_cursor: str | None
    created_count: int
    updated_count: int
