"""SQLAlchemy persistence for immutable creator-authored visual observations."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.models import ContentItem, ContentMediaAcquisitionState, ContentMediaAsset
from app.content.models import ContentVisualObservation as Model
from app.content.visual_observations import (
    ContentVisualObservation,
    RegisterContentVisualObservationInput,
)
from app.infrastructure.database import SessionLocal
from app.social.models import SocialAccount


class SqlAlchemyContentVisualObservationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def register(
        self, data: RegisterContentVisualObservationInput
    ) -> ContentVisualObservation | None:
        owned = await self._session.scalar(
            select(ContentMediaAsset.id)
            .join(ContentItem)
            .join(SocialAccount)
            .where(
                ContentMediaAsset.id == data.media_asset_id,
                ContentMediaAsset.content_item_id == data.content_item_id,
                ContentMediaAsset.acquisition_state == ContentMediaAcquisitionState.STORED,
                SocialAccount.creator_id == data.creator_id,
            )
            .with_for_update()
        )
        if owned is None:
            return None
        model = await self._session.scalar(
            select(Model).where(
                Model.media_asset_id == data.media_asset_id,
                Model.observed_at_ms == data.observed_at_ms,
                Model.observation_kind == data.observation_kind,
                Model.sha256 == data.sha256,
            )
        )
        if model is None:
            model = Model(
                media_asset_id=data.media_asset_id,
                observed_at_ms=data.observed_at_ms,
                observation_kind=data.observation_kind,
                observation=data.observation,
                sha256=data.sha256,
            )
            self._session.add(model)
            await self._session.flush()
        return _dto(model)


class SqlAlchemyContentVisualObservationReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def list_for_creator(
        self,
        creator_id: UUID,
        content_item_id: UUID,
        media_asset_id: UUID,
        limit: int,
    ) -> tuple[ContentVisualObservation, ...] | None:
        async with self._session_factory() as session:
            owned = await session.scalar(
                select(ContentMediaAsset.id)
                .join(ContentItem)
                .join(SocialAccount)
                .where(
                    ContentMediaAsset.id == media_asset_id,
                    ContentMediaAsset.content_item_id == content_item_id,
                    ContentMediaAsset.acquisition_state == ContentMediaAcquisitionState.STORED,
                    SocialAccount.creator_id == creator_id,
                )
            )
            if owned is None:
                return None
            rows = (
                await session.scalars(
                    select(Model)
                    .where(Model.media_asset_id == media_asset_id)
                    .order_by(Model.observed_at_ms.asc(), Model.id.asc())
                    .limit(limit)
                )
            ).all()
        return tuple(_dto(row) for row in rows)


def _dto(model: Model) -> ContentVisualObservation:
    return ContentVisualObservation(
        id=model.id,
        media_asset_id=model.media_asset_id,
        observed_at_ms=model.observed_at_ms,
        observation_kind=model.observation_kind,
        observation=model.observation,
        sha256=model.sha256,
        created_at=model.created_at,
    )
