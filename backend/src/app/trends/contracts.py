"""Normalized discovery contracts. Providers must establish rights before returning data."""

from datetime import datetime
from typing import Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

Language = Literal["ru", "en"]
Mode = Literal["fresh", "popular", "rising"]
Metric = Literal["views", "likes", "comments"]
Platform = Literal["instagram", "youtube"]
Source = Literal["all", "instagram", "youtube"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Text(Contract):
    ru: str = Field(max_length=500)
    en: str = Field(max_length=500)


class Category(Contract):
    id: str
    label: Text
    hashtags: tuple[str, ...]


class Observation(Contract):
    at: AwareDatetime
    value: int = Field(ge=0)


class MetricSeries(Contract):
    name: Metric
    observations: tuple[Observation, ...]


class Rights(Contract):
    display: bool = False
    creative_summary: bool = False
    cover: bool = False
    link: bool = False
    expires_at: AwareDatetime


class TrendItem(Contract):
    # Provider-local identity is NEVER a ContentItem or ReelProfile UUID.
    id: str = Field(pattern=r"^[a-z0-9_-]{1,80}$")
    provider: str
    source_id: str
    title: Text
    description: Text
    hashtags: tuple[str, ...]
    published_at: AwareDatetime | None
    updated_at: AwareDatetime
    rights: Rights
    # Only rights-reviewed, generic creative concepts. No transcript/caption in notes.
    theme: Text
    technique: Text
    metrics: tuple[MetricSeries, ...] = ()
    cover_path: str | None = None
    permalink: str | None = None
    platform: Platform = "instagram"
    channel_title: str | None = None
    channel_id: str | None = None
    duration_seconds: int | None = None
    api_version: str | None = None
    metric_definition: str | None = None
    # Search topic membership, authored by Silver Bullet, never inferred from API data.
    topic_ids: tuple[str, ...] = ()


class ProviderInfo(Contract):
    id: str
    name: str
    synthetic: bool
    active: bool
    popular_metric: Metric | None = None
    max_age_hours: int = Field(ge=1, le=168)
    platform: Platform = "instagram"
    growth_allowed: bool = True
    status: str = "ready"
    last_success_at: AwareDatetime | None = None
    retry_at: AwareDatetime | None = None


class TrendProvider(Protocol):
    """Provider adapters own API, pagination, quota and revocation checks.

    Return a bounded cached catalog of public inspiration. Never scrape/fetch video.
    A revoked provider returns active=False; cached entries must not survive that gate.
    """

    def info(self) -> ProviderInfo: ...

    async def discover(self, now: datetime) -> tuple[TrendItem, ...]: ...


class IdeaWorkspace(Protocol):
    async def save(self, note: str, language: Language) -> dict[str, object]: ...


class SaveIdea(Contract):
    item_id: str = Field(pattern=r"^[a-z0-9_-]{1,80}$")
    language: Language
    youtube_consent: bool = False
