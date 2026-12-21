"""Reuse the canonical media slot lock for source writes and delayed recovery."""

from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.content.media_analysis_artifacts import MediaAnalysisSourceChangedError
from app.content.models import ContentMediaAsset, ContentMediaKind
from app.infrastructure.persistence.social_content import provider_media_slot_advisory_keys


async def lock_media_slot(
    session: AsyncSession, content_id: UUID, kind: ContentMediaKind = ContentMediaKind.VIDEO
) -> None:
    one, two = provider_media_slot_advisory_keys(content_id, kind)
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:one, :two)"), {"one": one, "two": two}
    )


async def lock_current_media(
    session: AsyncSession,
    asset_id: UUID,
    *,
    revision: int | None = None,
    sha256: str | None = None,
) -> None:
    source = (
        await session.execute(
            select(ContentMediaAsset.content_item_id, ContentMediaAsset.media_kind).where(
                ContentMediaAsset.id == asset_id
            )
        )
    ).one_or_none()
    if source is None:
        raise MediaAnalysisSourceChangedError("source removed")
    item, kind = source
    await lock_media_slot(session, item, kind)
    current = await session.scalar(
        select(ContentMediaAsset.id)
        .where(
            ContentMediaAsset.content_item_id == item,
            ContentMediaAsset.media_kind == kind,
        )
        .order_by(ContentMediaAsset.created_at.desc(), ContentMediaAsset.id.desc())
        .limit(1)
    )
    if current != asset_id:
        raise MediaAnalysisSourceChangedError("source superseded")

    asset = await session.scalar(
        select(ContentMediaAsset).where(ContentMediaAsset.id == asset_id).with_for_update()
    )
    if (
        asset is None
        or (revision is not None and asset.source_revision != revision)
        or (sha256 is not None and asset.sha256 != sha256)
    ):
        raise MediaAnalysisSourceChangedError("source identity changed")
