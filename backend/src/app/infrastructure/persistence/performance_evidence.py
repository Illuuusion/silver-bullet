from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analytics.performance_evidence import CreatorMetricObservation, MetricObservation
from app.content.models import ContentItem, MetricSnapshot
from app.infrastructure.database import SessionLocal
from app.social.models import SocialAccount


class SqlAlchemyContentPerformanceEvidenceRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def metric_history(
        self, creator_id: UUID, content_item_id: UUID
    ) -> tuple[MetricObservation, ...] | None:
        async with self._session_factory() as session:
            content_id = await session.scalar(
                select(ContentItem.id)
                .join(SocialAccount)
                .where(ContentItem.id == content_item_id, SocialAccount.creator_id == creator_id)
            )
            if content_id is None:
                return None
            rows = (
                await session.scalars(
                    select(MetricSnapshot)
                    .join(ContentItem)
                    .join(SocialAccount)
                    .where(
                        ContentItem.id == content_item_id, SocialAccount.creator_id == creator_id
                    )
                    .order_by(MetricSnapshot.metric_name, MetricSnapshot.observed_at)
                )
            ).all()
        return tuple(MetricObservation(x.metric_name, x.metric_value, x.observed_at) for x in rows)

    async def creator_metric_history(
        self, creator_id: UUID
    ) -> tuple[CreatorMetricObservation, ...]:
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(MetricSnapshot)
                    .join(ContentItem)
                    .join(SocialAccount)
                    .where(SocialAccount.creator_id == creator_id)
                    .order_by(
                        MetricSnapshot.metric_name,
                        MetricSnapshot.observed_at,
                        ContentItem.id,
                    )
                )
            ).all()
        return tuple(
            CreatorMetricObservation(
                content_item_id=row.content_item_id,
                metric_name=row.metric_name,
                metric_value=row.metric_value,
                observed_at=row.observed_at,
            )
            for row in rows
        )
