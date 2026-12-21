"""PostgreSQL read boundary for media measurement orchestration."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.media_measurements import StoredMediaAssetMetadata
from app.content.models import ContentMediaAsset
from app.infrastructure.database import SessionLocal


class SqlAlchemyMediaMeasurementAssetInspector:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def inspect(self, asset_id: UUID) -> StoredMediaAssetMetadata | None:
        async with self._session_factory() as session:
            asset = await session.scalar(
                select(ContentMediaAsset).where(ContentMediaAsset.id == asset_id)
            )
        if asset is None:
            return None
        return StoredMediaAssetMetadata(
            asset_id=asset.id,
            content_item_id=asset.content_item_id,
            acquisition_state=asset.acquisition_state.value,
            media_kind=asset.media_kind.value,
            storage_key=asset.storage_key,
            content_type=asset.content_type,
            byte_size=asset.byte_size,
            sha256=asset.sha256,
            duration_seconds=(
                str(asset.duration_seconds) if asset.duration_seconds is not None else None
            ),
        )
