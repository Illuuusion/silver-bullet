"""SQLAlchemy persistence for creator-specific observational patterns."""

from typing import cast
from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analytics.creator_feature_performance_patterns import (
    ContentFeaturePerformanceInput,
    CreatorFeaturePerformancePatterns,
    LatestMetricValue,
    pattern_from_payload,
)
from app.content.models import ContentFeatureBaseline, ContentItem, MetricSnapshot
from app.creators.models import Creator, CreatorFeaturePerformancePattern
from app.infrastructure.database import SessionLocal
from app.social.models import SocialAccount


class SqlAlchemyCreatorFeaturePerformancePatternRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_creator(self, creator_id: UUID) -> bool:
        return (
            await self._session.scalar(
                select(Creator.id).where(Creator.id == creator_id).with_for_update()
            )
            is not None
        )

    async def latest_inputs(self, creator_id: UUID) -> tuple[ContentFeaturePerformanceInput, ...]:
        latest_versions = (
            select(
                ContentFeatureBaseline.content_item_id,
                func.max(ContentFeatureBaseline.version).label("version"),
            )
            .join(ContentItem, ContentFeatureBaseline.content_item_id == ContentItem.id)
            .join(SocialAccount, ContentItem.social_account_id == SocialAccount.id)
            .where(SocialAccount.creator_id == creator_id)
            .group_by(ContentFeatureBaseline.content_item_id)
            .subquery()
        )
        baselines = list(
            await self._session.scalars(
                select(ContentFeatureBaseline)
                .join(
                    latest_versions,
                    and_(
                        ContentFeatureBaseline.content_item_id == latest_versions.c.content_item_id,
                        ContentFeatureBaseline.version == latest_versions.c.version,
                    ),
                )
                .order_by(ContentFeatureBaseline.content_item_id)
            )
        )
        item_ids = [item.content_item_id for item in baselines]
        if not item_ids:
            return ()
        snapshots = list(
            await self._session.scalars(
                select(MetricSnapshot)
                .where(MetricSnapshot.content_item_id.in_(item_ids))
                .order_by(
                    MetricSnapshot.content_item_id,
                    MetricSnapshot.metric_name,
                    MetricSnapshot.observed_at.desc(),
                    MetricSnapshot.id.desc(),
                )
            )
        )
        latest: dict[tuple[UUID, str], MetricSnapshot] = {}
        for snapshot in snapshots:
            latest.setdefault((snapshot.content_item_id, snapshot.metric_name), snapshot)
        return tuple(
            ContentFeaturePerformanceInput(
                content_item_id=baseline.content_item_id,
                feature_baseline_id=baseline.id,
                feature_baseline_version=baseline.version,
                feature_schema_version=baseline.schema_version,
                features=baseline.features,
                latest_metrics=tuple(
                    LatestMetricValue(
                        metric_name=snapshot.metric_name,
                        value=snapshot.metric_value,
                        observed_at=snapshot.observed_at,
                        metric_snapshot_id=snapshot.id,
                    )
                    for (content_id, _), snapshot in sorted(latest.items())
                    if content_id == baseline.content_item_id
                ),
            )
            for baseline in baselines
        )

    async def next_version(self, creator_id: UUID) -> int:
        latest = await self._session.scalar(
            select(func.max(CreatorFeaturePerformancePattern.version)).where(
                CreatorFeaturePerformancePattern.creator_id == creator_id
            )
        )
        return (latest or 0) + 1

    async def create(
        self,
        creator_id: UUID,
        version: int,
        schema_version: str,
        analysis_version: str,
        evidence: dict[str, object],
        lineage: dict[str, object],
    ) -> CreatorFeaturePerformancePatterns:
        model = CreatorFeaturePerformancePattern(
            creator_id=creator_id,
            version=version,
            schema_version=schema_version,
            analysis_version=analysis_version,
            evidence=evidence,
            lineage=lineage,
        )
        self._session.add(model)
        await self._session.flush()
        return artifact_from_model(model)


class SqlAlchemyCreatorFeaturePerformancePatternReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def latest(self, creator_id: UUID) -> CreatorFeaturePerformancePatterns | None:
        async with self._session_factory() as session:
            model = await session.scalar(
                select(CreatorFeaturePerformancePattern)
                .where(CreatorFeaturePerformancePattern.creator_id == creator_id)
                .order_by(CreatorFeaturePerformancePattern.version.desc())
                .limit(1)
            )
        return None if model is None else artifact_from_model(model)


def artifact_from_model(
    model: CreatorFeaturePerformancePattern,
) -> CreatorFeaturePerformancePatterns:
    raw_patterns = model.evidence.get("patterns", [])
    if not isinstance(raw_patterns, list):
        raw_patterns = []
    pattern_payloads = cast(list[object], raw_patterns)
    patterns = tuple(
        pattern_from_payload(cast(dict[str, object], value))
        for value in pattern_payloads
        if isinstance(value, dict)
    )
    return CreatorFeaturePerformancePatterns(
        id=model.id,
        creator_id=model.creator_id,
        version=model.version,
        schema_version=model.schema_version,
        analysis_version=model.analysis_version,
        patterns=patterns,
        lineage=model.lineage,
        created_at=model.created_at,
    )
