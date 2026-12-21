"""Owned thumbnail reads; optional team covers use the bounded SSRF-safe downloader."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.media_acquisition import MediaDownloaderPort
from app.content.media_measurements import StoredObjectMaterializer
from app.content.models import ContentItem, ContentMediaAsset, ContentMediaKind
from app.infrastructure.database import SessionLocal
from app.infrastructure.media_downloader import HttpxMediaDownloader
from app.social.models import SocialAccount, SocialConnection, SocialConnectionStatus

_cover_slots = asyncio.Semaphore(2)


class ReadReelThumbnail:
    def __init__(
        self,
        storage: StoredObjectMaterializer,
        sessions: async_sessionmaker[AsyncSession] = SessionLocal,
        *,
        provider_covers: bool = False,
        downloader: MediaDownloaderPort | None = None,
    ) -> None:
        self._storage, self._sessions = storage, sessions
        self._provider_covers = provider_covers
        self._downloader = downloader or HttpxMediaDownloader(max_download_bytes=1_048_576)

    async def execute(
        self, creator: UUID, content: UUID, account: UUID | None = None
    ) -> tuple[bytes, str] | None:
        async with self._sessions() as session:
            assets = tuple(
                await session.scalars(
                    select(ContentMediaAsset)
                    .join(ContentItem)
                    .join(SocialAccount)
                    .where(
                        ContentItem.id == content,
                        SocialAccount.creator_id == creator,
                        *([ContentItem.social_account_id == account] if account else []),
                        ContentMediaAsset.media_kind == ContentMediaKind.IMAGE,
                        ContentMediaAsset.acquisition_state == "stored",
                        ContentMediaAsset.byte_size <= 1_048_576,
                        ContentMediaAsset.content_type.in_(
                            ("image/jpeg", "image/png", "image/webp")
                        ),
                    )
                    .order_by(
                        case(
                            (ContentMediaAsset.source_url.is_not(None), 0),
                            (ContentMediaAsset.preview_source == "video_frame", 2),
                            else_=1,
                        ),
                        ContentMediaAsset.created_at.desc(),
                    )
                    .limit(3)
                )
            )
        for asset in assets:
            assert asset.storage_key and asset.content_type
            try:
                with TemporaryDirectory(prefix="reel-thumbnail-") as directory:
                    path = Path(directory) / "preview"
                    result = await self._storage.download_to_file(
                        asset.storage_key, path, max_bytes=1_048_576
                    )
                    if result.sha256 != asset.sha256 or result.byte_size != asset.byte_size:
                        continue
                    return path.read_bytes(), asset.content_type
            except Exception:
                # Missing/removed object falls back to another persisted preview.
                continue
        if self._provider_covers:
            return await self._cover(creator, content, account)
        return None

    async def _cover(
        self, creator: UUID, content: UUID, account: UUID | None
    ) -> tuple[bytes, str] | None:
        # Only an imported image reference belonging to this session's account.
        query = (
            select(
                ContentMediaAsset.id,
                ContentMediaAsset.source_url,
                ContentMediaAsset.source_revision,
                SocialConnection.authorization_generation,
            )
            .select_from(ContentMediaAsset)
            .join(ContentItem)
            .join(SocialAccount)
            .join(SocialConnection, SocialConnection.social_account_id == SocialAccount.id)
            .where(
                ContentItem.id == content,
                SocialAccount.creator_id == creator,
                SocialAccount.id == account,
                ContentMediaAsset.media_kind == "image",
                ContentMediaAsset.source_url.is_not(None),
                SocialConnection.status == SocialConnectionStatus.ACTIVE,
                SocialConnection.granted_scopes.contains(["instagram_business_basic"]),
            )
            .order_by(ContentMediaAsset.created_at.desc())
            .limit(1)
        )
        async with self._sessions() as session:
            source = (await session.execute(query)).first()
        if source is None or not isinstance(source[1], str):
            return None
        source_url = cast(str, source[1])
        try:
            parsed = urlsplit(source_url)
        except ValueError:
            return None
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not any(
            host == domain or host.endswith("." + domain)
            for domain in ("cdninstagram.com", "fbcdn.net")
        ):
            return None
        try:
            async with asyncio.timeout(10), _cover_slots:
                image = await self._downloader.download(source_url, "image")
            try:
                if image.content_type not in {"image/jpeg", "image/png", "image/webp"}:
                    return None
                data = image.path.read_bytes()
                if not 0 < len(data) <= 1_048_576:
                    return None
            finally:
                image.path.unlink(missing_ok=True)
            # Recheck ownership/reference/generation after external I/O.
            async with self._sessions() as session:
                current = (await session.execute(query)).first()
            return (data, image.content_type) if current == source else None
        except Exception:
            return None
