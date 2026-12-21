from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID


@dataclass(frozen=True, kw_only=True)
class ReadSocialAccount:
    id: UUID
    provider: str
    provider_account_id: str
    handle: str | None
    display_name: str | None
    account_type: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, kw_only=True)
class ReadContentItem:
    id: UUID
    provider_content_id: str
    kind: str
    caption: str | None
    permalink: str | None
    published_at: datetime | None
    duration_seconds: Decimal | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, kw_only=True)
class ReadMetricSnapshot:
    metric_name: str
    metric_value: Decimal
    observed_at: datetime
