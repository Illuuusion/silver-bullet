"""SQLAlchemy persistence for immutable canonical content media metadata."""

from dataclasses import replace
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.analysis_retry import AnalysisRecoveryContext
from app.content.media_acquisition import (
    AcquirableContentMediaAsset,
    DownloadedMedia,
    StaleMediaReferenceError,
)
from app.content.media_analysis_artifacts import MediaAnalysisSourceChangedError
from app.content.media_assets import ContentMediaAsset, RegisterContentMediaAssetInput
from app.content.models import ContentItem, ContentMediaAcquisitionState, ContentMediaKind
from app.content.models import ContentMediaAsset as ContentMediaAssetModel
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.media_source_fence import lock_current_media, lock_media_slot
from app.social.models import SocialAccount
from app.workflows.media_outbox import enqueue_video_analyses, ensure_recovery_video_analyses


class SqlAlchemyContentMediaAssetRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def register(
        self, input_data: RegisterContentMediaAssetInput
    ) -> ContentMediaAsset | None:
        await lock_media_slot(
            self._session, input_data.content_item_id, ContentMediaKind(input_data.media_kind)
        )
        owned = await self._session.scalar(
            select(ContentItem.id)
            .join(SocialAccount, ContentItem.social_account_id == SocialAccount.id)
            .where(
                ContentItem.id == input_data.content_item_id,
                SocialAccount.creator_id == input_data.creator_id,
            )
            .with_for_update()
        )
        if owned is None:
            return None
        model = await self._session.scalar(
            select(ContentMediaAssetModel).where(
                ContentMediaAssetModel.content_item_id == input_data.content_item_id,
                ContentMediaAssetModel.sha256 == input_data.sha256,
            )
        )
        if model is None:
            model = ContentMediaAssetModel(
                content_item_id=input_data.content_item_id,
                acquisition_state=ContentMediaAcquisitionState.STORED,
                storage_key=input_data.storage_key,
                media_kind=input_data.media_kind,
                content_type=input_data.content_type,
                byte_size=input_data.byte_size,
                sha256=input_data.sha256,
            )
            self._session.add(model)
            await self._session.flush()
        return _asset(model)

    async def preview_is_stored(self, content_id: UUID, key: str) -> bool:
        return (
            await self._session.scalar(
                select(ContentMediaAssetModel.id).where(
                    ContentMediaAssetModel.content_item_id == content_id,
                    ContentMediaAssetModel.storage_key == key,
                    ContentMediaAssetModel.acquisition_state == ContentMediaAcquisitionState.STORED,
                )
            )
            is not None
        )

    async def register_preview(
        self, source: AcquirableContentMediaAsset, preview: DownloadedMedia, key: str
    ) -> str:
        await lock_media_slot(self._session, source.content_item_id, ContentMediaKind.IMAGE)
        current = await self._session.scalar(
            select(ContentMediaAssetModel)
            .where(ContentMediaAssetModel.id == source.id)
            .with_for_update()
        )
        if (
            current is None
            or current.source_revision != source.source_revision
            or current.sha256 != source.sha256
        ):
            raise StaleMediaReferenceError("source_reference_changed")
        existing = await self._session.scalar(
            select(ContentMediaAssetModel).where(
                ContentMediaAssetModel.content_item_id == source.content_item_id,
                ContentMediaAssetModel.sha256 == preview.sha256,
            )
        )
        if existing is not None:
            assert existing.storage_key is not None
            return existing.storage_key
        self._session.add(
            ContentMediaAssetModel(
                content_item_id=source.content_item_id,
                preview_source="video_frame",
                media_kind=ContentMediaKind.IMAGE,
                acquisition_state=ContentMediaAcquisitionState.STORED,
                storage_key=key,
                source_url=None,
                source_revision=source.source_revision,
                content_type=preview.content_type,
                byte_size=preview.byte_size,
                sha256=preview.sha256,
            )
        )
        await self._session.flush()
        return key

    async def get_for_acquisition(
        self, creator_id: UUID | None, asset_id: UUID
    ) -> AcquirableContentMediaAsset | None:
        statement = select(ContentMediaAssetModel).where(ContentMediaAssetModel.id == asset_id)
        if creator_id is not None:
            statement = (
                statement.join(
                    ContentItem, ContentMediaAssetModel.content_item_id == ContentItem.id
                )
                .join(SocialAccount, ContentItem.social_account_id == SocialAccount.id)
                .where(SocialAccount.creator_id == creator_id)
            )
        model = await self._session.scalar(statement)
        return _acquirable_asset(model) if model is not None else None

    async def mark_stored(
        self,
        asset_id: UUID,
        *,
        storage_key: str,
        content_type: str,
        byte_size: int,
        sha256: str,
        source_url: str,
        source_revision: int,
        recovery: AnalysisRecoveryContext | None = None,
    ) -> AcquirableContentMediaAsset:
        if recovery is not None:
            if recovery.asset_id != asset_id or recovery.source_revision != source_revision:
                raise StaleMediaReferenceError("recovery identity changed")
            try:
                await lock_current_media(
                    self._session,
                    asset_id,
                    revision=recovery.source_revision,
                    sha256=recovery.source_sha256,
                )
            except MediaAnalysisSourceChangedError:
                raise StaleMediaReferenceError("source superseded") from None
        model = await self._session.scalar(
            select(ContentMediaAssetModel)
            .where(ContentMediaAssetModel.id == asset_id)
            .with_for_update()
        )
        if model is None:
            raise RuntimeError("media asset disappeared during acquisition")
        if model.source_revision != source_revision or model.source_url != source_url:
            raise StaleMediaReferenceError("source_reference_changed")
        if model.acquisition_state == ContentMediaAcquisitionState.STORED:
            if recovery is not None and model.media_kind.value == "video":
                await ensure_recovery_video_analyses(
                    self._session, replace(recovery, source_sha256=model.sha256)
                )
            return _acquirable_asset(model)
        if model.acquisition_state != ContentMediaAcquisitionState.REFERENCED:
            raise StaleMediaReferenceError("source_reference_changed")
        if (
            recovery is not None
            and recovery.source_sha256 is not None
            and recovery.source_sha256 != sha256
        ):
            raise StaleMediaReferenceError("recovery source hash changed")
        model.acquisition_state = ContentMediaAcquisitionState.STORED
        model.storage_key = storage_key
        model.content_type = content_type
        model.byte_size = byte_size
        model.sha256 = sha256
        if model.media_kind.value == "video":
            if recovery is None:
                enqueue_video_analyses(self._session, model.id)
            else:
                await ensure_recovery_video_analyses(
                    self._session, replace(recovery, source_sha256=model.sha256)
                )
        await self._session.flush()
        return _acquirable_asset(model)


class SqlAlchemyContentMediaAssetReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def list_for_creator(
        self, creator_id: UUID, content_item_id: UUID
    ) -> tuple[ContentMediaAsset, ...] | None:
        async with self._session_factory() as session:
            owned = await session.scalar(
                select(ContentItem.id)
                .join(SocialAccount)
                .where(ContentItem.id == content_item_id, SocialAccount.creator_id == creator_id)
            )
            if owned is None:
                return None
            models = (
                await session.scalars(
                    select(ContentMediaAssetModel)
                    .where(
                        ContentMediaAssetModel.content_item_id == content_item_id,
                        ContentMediaAssetModel.acquisition_state
                        == ContentMediaAcquisitionState.STORED,
                    )
                    .order_by(
                        ContentMediaAssetModel.created_at.desc(), ContentMediaAssetModel.id.desc()
                    )
                )
            ).all()
        return tuple(_asset(model) for model in models)


def _asset(model: ContentMediaAssetModel) -> ContentMediaAsset:
    assert model.storage_key is not None
    assert model.content_type is not None
    assert model.byte_size is not None
    assert model.sha256 is not None
    return ContentMediaAsset(
        model.id,
        model.content_item_id,
        model.storage_key,
        model.media_kind,
        model.content_type,
        model.byte_size,
        model.sha256,
        model.created_at,
    )


def _acquirable_asset(model: ContentMediaAssetModel) -> AcquirableContentMediaAsset:
    if model.acquisition_state == ContentMediaAcquisitionState.REFERENCED:
        assert model.source_url is not None
    return AcquirableContentMediaAsset(
        id=model.id,
        content_item_id=model.content_item_id,
        source_url=model.source_url or "",
        media_kind=model.media_kind.value,
        acquisition_state=model.acquisition_state.value,
        storage_key=model.storage_key,
        content_type=model.content_type,
        byte_size=model.byte_size,
        sha256=model.sha256,
        source_revision=model.source_revision,
    )
