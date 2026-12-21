"""Bounded read-only projection of owned imported observations, without inference."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.models import ContentItem, MetricSnapshot
from app.infrastructure.database import SessionLocal
from app.infrastructure.publication_urls import safe_reel_permalink
from app.social.application.catalog import CatalogMetric, CatalogPeriod, CatalogSort, engagement
from app.social.models import SocialAccount

METRICS = (
    "views",
    "reach",
    "likes",
    "comments",
    "shares",
    "saves",
    "watch_time_total_ms",
    "watch_time_average_ms",
)


PilotMetric = CatalogMetric


class PilotReelInsights(BaseModel):
    content_id: UUID
    media_id: str
    permalink: str | None = None
    caption: str | None
    published_at: datetime | None
    metrics: dict[str, PilotMetric | None]
    engagement_percent: str | None = None
    views_7d: str | None = None
    views_7d_observed_at: datetime | None = None


class ReadPilotInsights:
    def __init__(self, sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self.sessions = sessions

    async def execute(
        self,
        creator: UUID,
        account: UUID,
        offset: int = 0,
        *,
        limit: int | None = 50,
        sort: CatalogSort = "newest",
        period: CatalogPeriod = "all",
    ) -> tuple[PilotReelInsights, ...]:
        async with self.sessions() as session:
            query = (
                select(ContentItem)
                .join(SocialAccount)
                .where(
                    SocialAccount.creator_id == creator,
                    SocialAccount.id == account,
                    ContentItem.kind == "short_video",
                )
            )
            if period != "all":
                query = query.where(
                    ContentItem.published_at
                    >= datetime.now(UTC) - timedelta(days=30 if period == "30d" else 365)
                )
            items = tuple(
                await session.scalars(
                    query.order_by(ContentItem.published_at.desc().nulls_last(), ContentItem.id)
                )
            )
            if not items:
                return ()
            rows = await session.scalars(
                select(MetricSnapshot)
                .where(
                    MetricSnapshot.content_item_id.in_([item.id for item in items]),
                    MetricSnapshot.metric_name.in_(METRICS),
                )
                .distinct(MetricSnapshot.content_item_id, MetricSnapshot.metric_name)
                .order_by(
                    MetricSnapshot.content_item_id,
                    MetricSnapshot.metric_name,
                    MetricSnapshot.observed_at.desc(),
                    MetricSnapshot.id.desc(),
                )
            )
            metrics = {
                (row.content_item_id, row.metric_name): PilotMetric(
                    value=str(row.metric_value), observed_at=row.observed_at
                )
                for row in rows
            }
            # Same forward-only 7d + 12h window as analytics.metric_horizons.
            horizon_rows = await session.scalars(
                select(MetricSnapshot)
                .join(ContentItem)
                .where(
                    ContentItem.social_account_id == account,
                    MetricSnapshot.metric_name == "views",
                    MetricSnapshot.observed_at >= ContentItem.published_at + timedelta(days=7),
                    MetricSnapshot.observed_at
                    <= ContentItem.published_at + timedelta(days=7, hours=12),
                )
                .distinct(MetricSnapshot.content_item_id)
                .order_by(
                    MetricSnapshot.content_item_id, MetricSnapshot.observed_at, MetricSnapshot.id
                )
            )
            horizon = {row.content_item_id: row for row in horizon_rows}
            result = [
                PilotReelInsights(
                    content_id=item.id,
                    media_id=item.external_content_id,
                    caption=item.caption,
                    permalink=safe_reel_permalink(item.permalink),
                    published_at=item.published_at,
                    metrics={name: metrics.get((item.id, name)) for name in METRICS},
                    views_7d=str(horizon[item.id].metric_value) if item.id in horizon else None,
                    views_7d_observed_at=horizon[item.id].observed_at
                    if item.id in horizon
                    else None,
                )
                for item in items
            ]
            for item in result:
                score = engagement(item.metrics)
                item.engagement_percent = str(score) if score is not None else None
            if sort != "newest":

                def value(item: PilotReelInsights) -> Decimal | None:
                    if sort == "engagement":
                        return (
                            Decimal(item.engagement_percent)
                            if item.engagement_percent is not None
                            else None
                        )
                    if sort == "views_7d":
                        return Decimal(item.views_7d) if item.views_7d is not None else None
                    metric = item.metrics.get(sort)
                    return Decimal(metric.value) if metric is not None else None

                # Stable newest/UUID tie-break; missing values follow measured zero.
                result.sort(
                    key=lambda item: (value(item) is not None, value(item) or Decimal(0)),
                    reverse=True,
                )
            return tuple(result[offset : offset + limit] if limit is not None else result[offset:])
