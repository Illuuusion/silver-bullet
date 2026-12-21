"""SQLAlchemy reads for one creator-owned deterministic content intelligence context."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analytics.content_feature_baselines import ContentFeatureBaseline
from app.analytics.content_intelligence_context import (
    ContentIntelligenceContextSource,
    ContentVisualObservationFact,
)
from app.analytics.performance_evidence import MetricObservation
from app.content.models import (
    ContentFeatureBaseline as ContentFeatureBaselineModel,
)
from app.content.models import (
    ContentItem,
    ContentMediaAsset,
    ContentVisualObservation,
    MetricSnapshot,
)
from app.content.models import (
    ContentTranscript as ContentTranscriptModel,
)
from app.content.transcripts import ContentTranscript
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.transcript_evidence_selection import (
    selected_transcript_predicate,
)
from app.social.models import SocialAccount

MAX_CONTEXT_TRANSCRIPTS = 100
MAX_CONTEXT_VISUAL_OBSERVATIONS = 100


class SqlAlchemyContentIntelligenceContextRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def context_for_creator(
        self, creator_id: UUID, content_item_id: UUID
    ) -> ContentIntelligenceContextSource | None:
        async with self._session_factory() as session:
            owned = await session.scalar(
                select(ContentItem.id)
                .join(SocialAccount)
                .where(
                    ContentItem.id == content_item_id,
                    SocialAccount.creator_id == creator_id,
                )
            )
            if owned is None:
                return None
            metrics = list(
                await session.scalars(
                    select(MetricSnapshot)
                    .where(MetricSnapshot.content_item_id == content_item_id)
                    .order_by(
                        MetricSnapshot.metric_name,
                        MetricSnapshot.observed_at,
                        MetricSnapshot.id,
                    )
                )
            )
            feature = await session.scalar(
                select(ContentFeatureBaselineModel)
                .where(ContentFeatureBaselineModel.content_item_id == content_item_id)
                .order_by(ContentFeatureBaselineModel.version.desc())
                .limit(1)
            )
            transcripts = list(
                await session.scalars(
                    select(ContentTranscriptModel)
                    .join(ContentMediaAsset)
                    .where(
                        ContentMediaAsset.content_item_id == content_item_id,
                        selected_transcript_predicate(),
                    )
                    .order_by(
                        ContentTranscriptModel.created_at.desc(), ContentTranscriptModel.id.desc()
                    )
                    .limit(MAX_CONTEXT_TRANSCRIPTS)
                )
            )
            observations = list(
                await session.scalars(
                    select(ContentVisualObservation)
                    .join(ContentMediaAsset)
                    .where(ContentMediaAsset.content_item_id == content_item_id)
                    .order_by(
                        ContentVisualObservation.created_at.desc(),
                        ContentVisualObservation.id.desc(),
                    )
                    .limit(MAX_CONTEXT_VISUAL_OBSERVATIONS)
                )
            )
        return ContentIntelligenceContextSource(
            metric_observations=tuple(
                MetricObservation(row.metric_name, row.metric_value, row.observed_at)
                for row in metrics
            ),
            latest_feature_baseline=None if feature is None else _feature_baseline(feature),
            transcripts=tuple(
                ContentTranscript(
                    row.id,
                    row.media_asset_id,
                    row.language,
                    row.text,
                    row.sha256,
                    row.created_at,
                    row.origin,
                    row.stt_version,
                    row.model_id,
                    row.config_version,
                )
                for row in transcripts
            ),
            visual_observations=tuple(
                ContentVisualObservationFact(row.media_asset_id, row.observation_kind)
                for row in observations
            ),
        )


def _feature_baseline(model: ContentFeatureBaselineModel) -> ContentFeatureBaseline:
    return ContentFeatureBaseline(
        id=model.id,
        content_item_id=model.content_item_id,
        version=model.version,
        schema_version=model.schema_version,
        features=model.features,
        created_at=model.created_at,
    )
