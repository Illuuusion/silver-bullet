"""SQLAlchemy persistence for immutable content brief outcome snapshots."""

from datetime import datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analytics.content_feature_baselines import ContentFeatureBaseline
from app.analytics.content_intelligence_context import (
    ContentIntelligenceContext,
    TranscriptEvidenceSummary,
    VisualObservationEvidenceSummary,
)
from app.analytics.performance_evidence import MetricEvidence
from app.infrastructure.database import SessionLocal
from app.planning.content_brief_outcome_snapshots import (
    ContentBriefOutcomeSnapshot,
    LockedContentBrief,
)
from app.planning.models import ContentBrief, ContentBriefStatus
from app.planning.models import ContentBriefOutcomeSnapshot as SnapshotModel


class SqlAlchemyContentBriefOutcomeSnapshotRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_published_brief(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> LockedContentBrief | None:
        brief = await self._session.scalar(
            select(ContentBrief)
            .where(
                ContentBrief.id == content_brief_id,
                ContentBrief.creator_id == creator_id,
            )
            .with_for_update()
        )
        if brief is None:
            return None
        return LockedContentBrief(
            status=brief.status,
            published_content_item_id=(
                brief.published_content_item_id
                if brief.status == ContentBriefStatus.PUBLISHED.value
                else None
            ),
        )

    async def next_version(self, content_brief_id: UUID) -> int:
        latest = await self._session.scalar(
            select(func.max(SnapshotModel.version)).where(
                SnapshotModel.content_brief_id == content_brief_id
            )
        )
        return (latest or 0) + 1

    async def create(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
        published_content_item_id: UUID,
        version: int,
        schema_version: str,
        evidence: dict[str, object],
    ) -> ContentBriefOutcomeSnapshot:
        model = SnapshotModel(
            creator_id=creator_id,
            content_brief_id=content_brief_id,
            published_content_item_id=published_content_item_id,
            version=version,
            schema_version=schema_version,
            evidence=evidence,
        )
        self._session.add(model)
        await self._session.flush()
        return snapshot_from_model(model)


class SqlAlchemyContentBriefOutcomeSnapshotReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def latest(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBriefOutcomeSnapshot | None:
        async with self._session_factory() as session:
            model = await session.scalar(
                select(SnapshotModel)
                .where(
                    SnapshotModel.creator_id == creator_id,
                    SnapshotModel.content_brief_id == content_brief_id,
                )
                .order_by(SnapshotModel.version.desc())
                .limit(1)
            )
        return None if model is None else snapshot_from_model(model)


def snapshot_from_model(model: SnapshotModel) -> ContentBriefOutcomeSnapshot:
    metrics_data = cast(list[dict[str, object]], model.evidence["metrics"])
    metrics = tuple(
        MetricEvidence(
            metric_name=str(metric["metric_name"]),
            first_value=Decimal(str(metric["first_value"])),
            first_observed_at=datetime.fromisoformat(str(metric["first_observed_at"])),
            latest_value=Decimal(str(metric["latest_value"])),
            latest_observed_at=datetime.fromisoformat(str(metric["latest_observed_at"])),
            absolute_change=Decimal(str(metric["absolute_change"])),
            observation_count=int(str(metric["observation_count"])),
        )
        for metric in metrics_data
    )
    context_data = model.evidence.get("content_intelligence_context")
    return ContentBriefOutcomeSnapshot(
        id=model.id,
        creator_id=model.creator_id,
        content_brief_id=model.content_brief_id,
        published_content_item_id=model.published_content_item_id,
        version=model.version,
        schema_version=model.schema_version,
        metrics=metrics,
        created_at=model.created_at,
        content_intelligence_context=(
            None
            if context_data is None
            else _content_intelligence_context(
                cast(dict[str, object], context_data),
                metrics,
            )
        ),
    )


def _content_intelligence_context(
    data: dict[str, object],
    metrics: tuple[MetricEvidence, ...],
) -> ContentIntelligenceContext:
    feature_data = data["latest_feature_baseline"]
    transcript_data = cast(dict[str, object], data["transcript_evidence"])
    visual_data = cast(dict[str, object], data["visual_observation_evidence"])
    return ContentIntelligenceContext(
        content_item_id=UUID(str(data["published_content_item_id"])),
        metrics=metrics,
        latest_feature_baseline=(
            None
            if feature_data is None
            else _feature_baseline(
                cast(dict[str, object], feature_data),
                UUID(str(data["published_content_item_id"])),
            )
        ),
        transcript_evidence=TranscriptEvidenceSummary(
            included_transcript_count=int(str(transcript_data["included_transcript_count"])),
            character_count_total=int(str(transcript_data["character_count_total"])),
            non_whitespace_character_count_total=int(
                str(transcript_data["non_whitespace_character_count_total"])
            ),
            line_count_total=int(str(transcript_data["line_count_total"])),
            whitespace_delimited_token_count_total=int(
                str(transcript_data["whitespace_delimited_token_count_total"])
            ),
        ),
        visual_observation_evidence=VisualObservationEvidenceSummary(
            included_observation_count=int(str(visual_data["included_observation_count"])),
            contributing_media_asset_count=int(str(visual_data["contributing_media_asset_count"])),
            observation_kind_counts={
                str(kind): int(str(count))
                for kind, count in cast(
                    dict[object, object], visual_data["observation_kind_counts"]
                ).items()
            },
        ),
    )


def _feature_baseline(data: dict[str, object], content_item_id: UUID) -> ContentFeatureBaseline:
    return ContentFeatureBaseline(
        id=UUID(str(data["id"])),
        content_item_id=content_item_id,
        version=int(str(data["version"])),
        schema_version=str(data["schema_version"]),
        features=cast(dict[str, object], data["features"]),
        created_at=datetime.fromisoformat(str(data["created_at"])),
    )
