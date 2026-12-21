"""Synchronous acquisition of provider-referenced canonical media assets."""

import logging
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID, uuid4

from app.content.analysis_retry import AnalysisRecoveryContext

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AcquirableContentMediaAsset:
    id: UUID
    content_item_id: UUID
    source_url: str
    media_kind: str
    acquisition_state: str
    storage_key: str | None = None
    content_type: str | None = None
    byte_size: int | None = None
    sha256: str | None = None
    source_revision: int = 1


@dataclass(frozen=True)
class DownloadedMedia:
    path: Path
    content_type: str
    byte_size: int
    sha256: str


@dataclass(frozen=True)
class AcquireContentMediaAssetInput:
    creator_id: UUID | None
    content_media_asset_id: UUID
    source_revision: int | None = None
    recovery: AnalysisRecoveryContext | None = None


class ContentMediaAcquisitionError(Exception):
    """Raised when referenced bytes cannot safely become a stored media asset."""


class ContentMediaAcquisitionNotFoundError(ContentMediaAcquisitionError):
    """Raised when an asset is missing or not owned by the requested creator."""


class StaleMediaReferenceError(ContentMediaAcquisitionError):
    """The provider reference changed while bytes were being acquired."""


class MediaDownloaderPort(Protocol):
    async def download(self, source_url: str, media_kind: str) -> DownloadedMedia: ...


class PreviewGeneratorPort(Protocol):
    async def create(self, source: Path, /) -> DownloadedMedia: ...


class ObjectStoragePort(Protocol):
    async def put_object(self, key: str, source: Path, content_type: str) -> None: ...

    async def delete_object(self, key: str) -> None: ...


class ContentMediaAcquisitionRepository(Protocol):
    async def get_for_acquisition(
        self, creator_id: UUID | None, asset_id: UUID
    ) -> AcquirableContentMediaAsset | None: ...

    async def preview_is_stored(self, content_id: UUID, key: str) -> bool: ...

    async def register_preview(
        self, source: AcquirableContentMediaAsset, preview: DownloadedMedia, key: str
    ) -> str: ...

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
    ) -> AcquirableContentMediaAsset: ...


class ContentMediaAcquisitionUnitOfWork(Protocol):
    @property
    def content_media_assets(self) -> ContentMediaAcquisitionRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...


class AcquireContentMediaAsset:
    """Download then durably store bytes before marking the existing row stored."""

    def __init__(
        self,
        unit_of_work: ContentMediaAcquisitionUnitOfWork,
        downloader: MediaDownloaderPort,
        object_storage: ObjectStoragePort,
        preview_generator: PreviewGeneratorPort | None = None,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._downloader = downloader
        self._object_storage = object_storage
        self._preview_generator = preview_generator

    async def execute(self, data: AcquireContentMediaAssetInput) -> AcquirableContentMediaAsset:
        # Phase A: snapshot canonical state, then close the session before external I/O.
        async with self._unit_of_work:
            asset = await self._unit_of_work.content_media_assets.get_for_acquisition(
                data.creator_id, data.content_media_asset_id
            )
            if asset is None:
                raise ContentMediaAcquisitionNotFoundError
            if data.source_revision is not None and asset.source_revision != data.source_revision:
                raise StaleMediaReferenceError("source_reference_changed")
            if asset.acquisition_state == "stored":
                if data.recovery is not None:
                    assert asset.storage_key and asset.content_type and asset.sha256
                    assert asset.byte_size is not None
                    asset = await self._unit_of_work.content_media_assets.mark_stored(
                        asset.id,
                        storage_key=asset.storage_key,
                        content_type=asset.content_type,
                        byte_size=asset.byte_size,
                        sha256=asset.sha256,
                        source_url=asset.source_url,
                        source_revision=asset.source_revision,
                        recovery=data.recovery,
                    )
                    await self._unit_of_work.commit()
                return asset
            if asset.acquisition_state != "referenced":
                raise ContentMediaAcquisitionError("unsupported_acquisition_state")
        # Each attempt owns its key. A losing attempt can never delete a winner's bytes.
        key = storage_key_for(asset, uuid4())
        downloaded = await self._downloader.download(asset.source_url, asset.media_kind)
        if asset.media_kind == "image" and self._preview_generator is not None:
            try:
                normalized = await self._preview_generator.create(downloaded.path)
            finally:
                downloaded.path.unlink(missing_ok=True)
            downloaded = normalized
        uploaded = False
        retained = False
        try:
            await self._object_storage.put_object(key, downloaded.path, downloaded.content_type)
            uploaded = True
            # Phase C: the row lock serializes completion with provider rotation and
            # competing acquisitions. No network or storage call occurs under it.
            async with self._unit_of_work:
                stored = await self._unit_of_work.content_media_assets.mark_stored(
                    asset.id,
                    storage_key=key,
                    content_type=downloaded.content_type,
                    byte_size=downloaded.byte_size,
                    sha256=downloaded.sha256,
                    source_url=asset.source_url,
                    source_revision=asset.source_revision,
                    **({"recovery": data.recovery} if data.recovery is not None else {}),
                )
                await self._unit_of_work.commit()
            retained = stored.storage_key == key
            if asset.media_kind == "video" and self._preview_generator is not None:
                # Optional presentation artifact: failure must not lose acquired video.
                try:
                    preview = await self._preview_generator.create(downloaded.path)
                    preview_key = (
                        f"content/{asset.content_item_id}/{asset.id}/preview/{uuid4()}.jpg"
                    )
                    try:
                        await self._object_storage.put_object(
                            preview_key, preview.path, preview.content_type
                        )
                        async with self._unit_of_work:
                            canonical = (
                                await self._unit_of_work.content_media_assets.register_preview(
                                    stored, preview, preview_key
                                )
                            )
                            await self._unit_of_work.commit()
                        if canonical != preview_key:
                            await self._object_storage.delete_object(preview_key)
                    except BaseException:
                        # A preview commit acknowledgement may also be lost. Check
                        # canonical retention before compensating attempt bytes.
                        try:
                            async with self._unit_of_work:
                                kept = (
                                    await self._unit_of_work.content_media_assets.preview_is_stored(
                                        asset.content_item_id, preview_key
                                    )
                                )
                            if not kept:
                                await self._object_storage.delete_object(preview_key)
                        except Exception:
                            logger.warning(
                                "preview compensation unavailable",
                                extra={"asset_id": str(asset.id)},
                            )
                        raise
                    finally:
                        preview.path.unlink(missing_ok=True)
                except Exception:
                    logger.warning(
                        "optional media preview unavailable", extra={"asset_id": str(asset.id)}
                    )
            return stored
        finally:
            if uploaded and not retained:
                # A commit can succeed on PostgreSQL while its acknowledgement is
                # lost. Never delete bytes without checking the canonical key.
                should_delete = False
                try:
                    async with self._unit_of_work:
                        current = await self._unit_of_work.content_media_assets.get_for_acquisition(
                            data.creator_id, asset.id
                        )
                        should_delete = current is None or current.storage_key != key
                except BaseException:
                    logger.warning(
                        "media acquisition compensation state could not be checked",
                        extra={"asset_id": str(asset.id), "storage_key": key},
                    )
                if should_delete:
                    try:
                        await self._object_storage.delete_object(key)
                    except BaseException:
                        logger.warning(
                            "media acquisition compensation failed",
                            extra={"asset_id": str(asset.id), "storage_key": key},
                        )
            downloaded.path.unlink(missing_ok=True)


def storage_key_for(asset: AcquirableContentMediaAsset, attempt_id: UUID) -> str:
    """Attempt-specific immutable object key; UUID components prevent path traversal."""
    return f"content/{asset.content_item_id}/{asset.id}/attempt/{attempt_id}"
