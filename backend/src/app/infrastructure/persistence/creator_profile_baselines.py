"""SQLAlchemy persistence for immutable deterministic creator profile baselines."""

from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analytics.creator_profile_baselines import (
    CONTENT_UNDERSTANDING_FEATURE_SCHEMA_VERSIONS,
    MAX_TRANSCRIPT_EVIDENCE,
    MAX_VISUAL_OBSERVATION_EVIDENCE,
    ContentFeatureBaselineEvidence,
    CreatorProfileBaseline,
    OutcomeLearningEvidence,
    OutcomeLearningEvidenceBundle,
    VisualObservationEvidence,
)
from app.content.models import (
    ContentFeatureBaseline,
    ContentItem,
    ContentMediaAsset,
    ContentVisualObservation,
)
from app.content.models import ContentTranscript as ContentTranscriptModel
from app.content.transcripts import ContentTranscript
from app.creators.models import Creator
from app.creators.models import CreatorProfileBaseline as CreatorProfileBaselineModel
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.transcript_evidence_selection import (
    selected_transcript_predicate,
)
from app.planning.models import ContentBriefOutcomeLearning
from app.social.models import SocialAccount


class SqlAlchemyCreatorProfileBaselineRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_creator(self, creator_id: UUID) -> bool:
        locked_id = await self._session.scalar(
            select(Creator.id).where(Creator.id == creator_id).with_for_update()
        )
        return locked_id is not None

    async def next_version(self, creator_id: UUID) -> int:
        latest_version = await self._session.scalar(
            select(func.max(CreatorProfileBaselineModel.version)).where(
                CreatorProfileBaselineModel.creator_id == creator_id
            )
        )
        return (latest_version or 0) + 1

    async def latest_content_feature_evidence(
        self, creator_id: UUID
    ) -> tuple[ContentFeatureBaselineEvidence, ...]:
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
        models = list(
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
        return tuple(_content_feature_evidence(model) for model in models)

    async def owned_content_item_count(self, creator_id: UUID) -> int:
        count = await self._session.scalar(
            select(func.count(ContentItem.id))
            .join(SocialAccount, ContentItem.social_account_id == SocialAccount.id)
            .where(SocialAccount.creator_id == creator_id)
        )
        return count or 0

    async def outcome_learning_evidence(self, creator_id: UUID) -> OutcomeLearningEvidenceBundle:
        total_count = await self._session.scalar(
            select(func.count())
            .select_from(ContentBriefOutcomeLearning)
            .where(ContentBriefOutcomeLearning.creator_id == creator_id)
        )
        models = list(
            await self._session.scalars(
                select(ContentBriefOutcomeLearning)
                .where(ContentBriefOutcomeLearning.creator_id == creator_id)
                .order_by(
                    ContentBriefOutcomeLearning.created_at.desc(),
                    ContentBriefOutcomeLearning.id.desc(),
                )
                .limit(20)
            )
        )
        return OutcomeLearningEvidenceBundle(
            total_count=total_count or 0,
            latest=tuple(
                OutcomeLearningEvidence(
                    id=model.id,
                    content_brief_id=model.content_brief_id,
                    outcome_snapshot_id=model.outcome_snapshot_id,
                    what_worked=model.what_worked,
                    what_to_change=model.what_to_change,
                    created_at=model.created_at,
                )
                for model in models
            ),
        )

    async def transcripts_for_creator(self, creator_id: UUID) -> tuple[ContentTranscript, ...]:
        models = list(
            await self._session.scalars(
                select(ContentTranscriptModel)
                .join(ContentMediaAsset)
                .join(ContentItem)
                .join(SocialAccount)
                .where(
                    SocialAccount.creator_id == creator_id,
                    selected_transcript_predicate(),
                )
                .order_by(
                    ContentTranscriptModel.created_at.desc(),
                    ContentTranscriptModel.id.desc(),
                )
                .limit(MAX_TRANSCRIPT_EVIDENCE)
            )
        )
        return tuple(
            ContentTranscript(
                id=model.id,
                media_asset_id=model.media_asset_id,
                language=model.language,
                text=model.text,
                sha256=model.sha256,
                created_at=model.created_at,
                origin=model.origin,
                stt_version=model.stt_version,
                model_id=model.model_id,
                config_version=model.config_version,
            )
            for model in models
        )

    async def visual_observations_for_creator(
        self, creator_id: UUID
    ) -> tuple[VisualObservationEvidence, ...]:
        models = list(
            await self._session.scalars(
                select(ContentVisualObservation)
                .join(ContentMediaAsset)
                .join(ContentItem)
                .join(SocialAccount)
                .where(SocialAccount.creator_id == creator_id)
                .order_by(
                    ContentVisualObservation.created_at.desc(),
                    ContentVisualObservation.id.desc(),
                )
                .limit(MAX_VISUAL_OBSERVATION_EVIDENCE)
            )
        )
        return tuple(
            VisualObservationEvidence(
                id=model.id,
                media_asset_id=model.media_asset_id,
                observed_at_ms=model.observed_at_ms,
                observation_kind=model.observation_kind,
                sha256=model.sha256,
                created_at=model.created_at,
            )
            for model in models
        )

    async def create(
        self,
        creator_id: UUID,
        version: int,
        schema_version: str,
        evidence: dict[str, object],
    ) -> CreatorProfileBaseline:
        model = CreatorProfileBaselineModel(
            creator_id=creator_id,
            version=version,
            schema_version=schema_version,
            evidence=evidence,
        )
        self._session.add(model)
        await self._session.flush()
        return _baseline(model)

    async def latest(self, creator_id: UUID) -> CreatorProfileBaseline | None:
        model = await self._session.scalar(
            select(CreatorProfileBaselineModel)
            .where(CreatorProfileBaselineModel.creator_id == creator_id)
            .order_by(CreatorProfileBaselineModel.version.desc())
            .limit(1)
        )
        return None if model is None else _baseline(model)


def _baseline(model: CreatorProfileBaselineModel) -> CreatorProfileBaseline:
    return CreatorProfileBaseline(
        id=model.id,
        creator_id=model.creator_id,
        version=model.version,
        schema_version=model.schema_version,
        evidence=model.evidence,
        created_at=model.created_at,
    )


def _content_feature_evidence(
    model: ContentFeatureBaseline,
) -> ContentFeatureBaselineEvidence:
    features = model.features
    content_understanding = (
        model.schema_version in CONTENT_UNDERSTANDING_FEATURE_SCHEMA_VERSIONS
    )
    return ContentFeatureBaselineEvidence(
        content_item_id=model.content_item_id,
        baseline_id=model.id,
        version=model.version,
        schema_version=model.schema_version,
        caption_present=_required_bool(features, "caption_present"),
        caption_length=_required_int(features, "caption_length"),
        hashtag_count=_required_int(features, "hashtag_count"),
        mention_count=_required_int(features, "mention_count"),
        duration_present=features["duration_seconds"] is not None,
        published_at_present=_required_bool(features, "published_at_present"),
        transcript_present=(
            _required_bool(features, "transcript_present") if content_understanding else None
        ),
        transcript_count=(
            _required_int(features, "transcript_count") if content_understanding else None
        ),
        transcript_character_count_total=(
            _required_int(features, "transcript_character_count_total")
            if content_understanding
            else None
        ),
        transcript_non_whitespace_character_count_total=(
            _required_int(features, "transcript_non_whitespace_character_count_total")
            if content_understanding
            else None
        ),
        transcript_line_count_total=(
            _required_int(features, "transcript_line_count_total")
            if content_understanding
            else None
        ),
        transcript_whitespace_delimited_token_count_total=(
            _required_int(features, "transcript_whitespace_delimited_token_count_total")
            if content_understanding
            else None
        ),
        visual_evidence_present=(
            _required_bool(features, "visual_evidence_present") if content_understanding else None
        ),
        visual_observation_count=(
            _required_int(features, "visual_observation_count")
            if content_understanding
            else None
        ),
        visual_contributing_media_asset_count=(
            _required_int(features, "visual_contributing_media_asset_count")
            if content_understanding
            else None
        ),
        visual_observation_kind_count=(
            _required_int(features, "visual_observation_kind_count")
            if content_understanding
            else None
        ),
    )


def _required_bool(features: dict[str, object], key: str) -> bool:
    value = features[key]
    if not isinstance(value, bool):
        raise ValueError(f"content feature baseline {key} must be boolean")
    return value


def _required_int(features: dict[str, object], key: str) -> int:
    value = features[key]
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"content feature baseline {key} must be integer")
    return value


class SqlAlchemyCreatorProfileBaselineReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def latest(self, creator_id: UUID) -> CreatorProfileBaseline | None:
        async with self._session_factory() as session:
            model = await session.scalar(
                select(CreatorProfileBaselineModel)
                .where(CreatorProfileBaselineModel.creator_id == creator_id)
                .order_by(CreatorProfileBaselineModel.version.desc())
                .limit(1)
            )
        return None if model is None else _baseline(model)
