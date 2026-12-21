"""SQLAlchemy persistence for immutable deterministic content feature baselines."""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analytics.content_feature_baselines import (
    CanonicalContentFeatures,
    CanonicalMediaAsset,
    CanonicalVisualObservation,
    ContentFeatureBaseline,
)
from app.content.models import (
    ContentFeatureBaseline as ContentFeatureBaselineModel,
)
from app.content.models import (
    ContentItem,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentVisualObservation,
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


class SqlAlchemyContentFeatureBaselineRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def load_media_assets_for_analysis(
        self, creator_id: UUID, content_item_id: UUID
    ) -> tuple[CanonicalMediaAsset, ...] | None:
        content_id = await self._session.scalar(
            select(ContentItem.id)
            .join(SocialAccount, ContentItem.social_account_id == SocialAccount.id)
            .where(
                ContentItem.id == content_item_id,
                SocialAccount.creator_id == creator_id,
            )
        )
        if content_id is None:
            return None
        return await self._media_assets(content_item_id)

    async def lock_and_load_content_for_persistence(
        self, creator_id: UUID, content_item_id: UUID
    ) -> CanonicalContentFeatures | None:
        return await self._load_content(creator_id, content_item_id, lock=True)

    async def _load_content(
        self, creator_id: UUID, content_item_id: UUID, *, lock: bool
    ) -> CanonicalContentFeatures | None:
        query = (
            select(ContentItem)
            .join(SocialAccount, ContentItem.social_account_id == SocialAccount.id)
            .where(
                ContentItem.id == content_item_id,
                SocialAccount.creator_id == creator_id,
            )
        )
        if lock:
            query = query.with_for_update()
        item = await self._session.scalar(query)
        if item is None:
            return None
        transcripts = tuple(
            ContentTranscript(
                id=row.id,
                media_asset_id=row.media_asset_id,
                language=row.language,
                text=row.text,
                sha256=row.sha256,
                created_at=row.created_at,
                origin=row.origin,
                stt_version=row.stt_version,
                model_id=row.model_id,
                config_version=row.config_version,
            )
            for row in await self._session.scalars(
                select(ContentTranscriptModel)
                .join(ContentMediaAsset)
                .where(
                    ContentMediaAsset.content_item_id == content_item_id,
                    ContentMediaAsset.acquisition_state == ContentMediaAcquisitionState.STORED,
                    selected_transcript_predicate(),
                )
                .order_by(ContentTranscriptModel.created_at, ContentTranscriptModel.id)
            )
        )
        visual_observations = tuple(
            CanonicalVisualObservation(row.media_asset_id, row.observation_kind)
            for row in await self._session.scalars(
                select(ContentVisualObservation)
                .join(ContentMediaAsset)
                .where(
                    ContentMediaAsset.content_item_id == content_item_id,
                    ContentMediaAsset.acquisition_state == ContentMediaAcquisitionState.STORED,
                )
                .order_by(ContentVisualObservation.created_at, ContentVisualObservation.id)
            )
        )
        media_assets = await self._media_assets(content_item_id)
        return CanonicalContentFeatures(
            caption=item.caption,
            duration_seconds=item.duration_seconds,
            published_at=item.published_at,
            transcripts=transcripts,
            visual_observations=visual_observations,
            media_assets=media_assets,
        )

    async def _media_assets(self, content_item_id: UUID) -> tuple[CanonicalMediaAsset, ...]:
        rows = await self._session.scalars(
            select(ContentMediaAsset)
            .where(
                ContentMediaAsset.content_item_id == content_item_id,
                ContentMediaAsset.acquisition_state == ContentMediaAcquisitionState.STORED,
            )
            .order_by(ContentMediaAsset.created_at, ContentMediaAsset.id)
        )
        return tuple(_stored_media_asset(row) for row in rows)

    async def next_version(self, content_item_id: UUID) -> int:
        latest_version = await self._session.scalar(
            select(func.max(ContentFeatureBaselineModel.version)).where(
                ContentFeatureBaselineModel.content_item_id == content_item_id
            )
        )
        return (latest_version or 0) + 1

    async def create(
        self,
        content_item_id: UUID,
        version: int,
        schema_version: str,
        features: dict[str, object],
    ) -> ContentFeatureBaseline:
        model = ContentFeatureBaselineModel(
            content_item_id=content_item_id,
            version=version,
            schema_version=schema_version,
            features=features,
        )
        self._session.add(model)
        await self._session.flush()
        return _baseline(model)


def _stored_media_asset(row: ContentMediaAsset) -> CanonicalMediaAsset:
    assert row.storage_key is not None
    assert row.content_type is not None
    assert row.byte_size is not None
    assert row.sha256 is not None
    return CanonicalMediaAsset(
        row.id,
        row.storage_key,
        row.media_kind.value,
        row.content_type,
        row.byte_size,
        row.sha256,
    )


class SqlAlchemyContentFeatureBaselineReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def latest(
        self, creator_id: UUID, content_item_id: UUID
    ) -> ContentFeatureBaseline | None:
        async with self._session_factory() as session:
            model = await session.scalar(
                select(ContentFeatureBaselineModel)
                .join(ContentItem, ContentFeatureBaselineModel.content_item_id == ContentItem.id)
                .join(SocialAccount, ContentItem.social_account_id == SocialAccount.id)
                .where(
                    ContentFeatureBaselineModel.content_item_id == content_item_id,
                    SocialAccount.creator_id == creator_id,
                )
                .order_by(ContentFeatureBaselineModel.version.desc())
                .limit(1)
            )
        return None if model is None else _baseline(model)


def _baseline(model: ContentFeatureBaselineModel) -> ContentFeatureBaseline:
    return ContentFeatureBaseline(
        id=model.id,
        content_item_id=model.content_item_id,
        version=model.version,
        schema_version=model.schema_version,
        features=model.features,
        created_at=model.created_at,
    )
