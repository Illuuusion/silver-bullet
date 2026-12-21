from dataclasses import replace
from pathlib import Path
from types import TracebackType
from uuid import UUID

import pytest

from app.content.analysis_retry import AnalysisRecoveryContext
from app.content.media_acquisition import (
    AcquirableContentMediaAsset,
    AcquireContentMediaAsset,
    AcquireContentMediaAssetInput,
    ContentMediaAcquisitionNotFoundError,
    DownloadedMedia,
    StaleMediaReferenceError,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
ASSET_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
CONTENT_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")


class Repository:
    def __init__(self, asset: AcquirableContentMediaAsset | None) -> None:
        self.asset = asset
        self.preview_keys: list[str] = []

    async def preview_is_stored(self, content_id: UUID, key: str) -> bool:
        return content_id == CONTENT_ID and key in self.preview_keys

    async def register_preview(
        self, source: AcquirableContentMediaAsset, preview: DownloadedMedia, key: str
    ) -> str:
        assert self.asset == source
        self.preview_keys.append(key)
        return key

    async def get_for_acquisition(
        self, creator_id: UUID | None, asset_id: UUID
    ) -> AcquirableContentMediaAsset | None:
        return self.asset if creator_id == CREATOR_ID and asset_id == ASSET_ID else None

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
        assert recovery is None  # These legacy acquisition cases carry no recovery scope.
        assert self.asset is not None and asset_id == ASSET_ID
        if self.asset.source_url != source_url or self.asset.source_revision != source_revision:
            raise StaleMediaReferenceError("source_reference_changed")
        if self.asset.acquisition_state == "stored":
            return self.asset
        self.asset = replace(
            self.asset,
            acquisition_state="stored",
            storage_key=storage_key,
            content_type=content_type,
            byte_size=byte_size,
            sha256=sha256,
        )
        return self.asset


class Uow:
    def __init__(
        self,
        asset: AcquirableContentMediaAsset | None,
        *,
        commit_error: BaseException | None = None,
    ) -> None:
        self.content_media_assets = Repository(asset)
        self.committed = False
        self.active = False
        self._entry_asset: AcquirableContentMediaAsset | None = None
        self._commit_error = commit_error

    async def __aenter__(self) -> "Uow":
        self.active = True
        self._entry_asset = self.content_media_assets.asset
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is not None:
            self.content_media_assets.asset = self._entry_asset
        self.active = False
        return None

    async def commit(self) -> None:
        if self._commit_error is not None:
            raise self._commit_error
        self.committed = True


class Downloader:
    def __init__(self, downloaded: DownloadedMedia) -> None:
        self.downloaded = downloaded
        self.calls = 0

    async def download(self, source_url: str, media_kind: str) -> DownloadedMedia:
        self.calls += 1
        return self.downloaded


class Storage:
    def __init__(self) -> None:
        self.keys: list[str] = []
        self.deleted: list[str] = []

    async def put_object(self, key: str, source: Path, content_type: str) -> None:
        assert source.read_bytes() == b"media"
        self.keys.append(key)

    async def delete_object(self, key: str) -> None:
        self.deleted.append(key)


class UploadFailingStorage(Storage):
    async def put_object(self, key: str, source: Path, content_type: str) -> None:
        raise RuntimeError("upload failed")


class DeleteFailingStorage(Storage):
    async def delete_object(self, key: str) -> None:
        self.deleted.append(key)
        raise RuntimeError("delete failed")


@pytest.mark.asyncio
async def test_acquisition_transitions_same_asset_and_is_idempotent(tmp_path: Path) -> None:
    source = tmp_path / "download"
    source.write_bytes(b"media")
    downloaded = DownloadedMedia(source, "video/mp4", 5, "a" * 64)
    uow = Uow(referenced_asset())
    downloader = Downloader(downloaded)
    storage = Storage()
    service = AcquireContentMediaAsset(uow, downloader, storage)

    stored = await service.execute(AcquireContentMediaAssetInput(CREATOR_ID, ASSET_ID))

    assert stored.id == ASSET_ID
    assert stored.acquisition_state == "stored"
    assert stored.byte_size == 5 and stored.sha256 == "a" * 64
    assert len(storage.keys) == 1
    assert storage.keys[0].startswith(f"content/{CONTENT_ID}/{ASSET_ID}/attempt/")
    assert uow.committed and not source.exists()
    assert await service.execute(AcquireContentMediaAssetInput(CREATOR_ID, ASSET_ID)) == stored
    assert downloader.calls == 1


@pytest.mark.asyncio
async def test_acquisition_rejects_missing_or_unowned_asset(tmp_path: Path) -> None:
    source = tmp_path / "download"
    source.write_bytes(b"media")
    service = AcquireContentMediaAsset(
        Uow(None), Downloader(DownloadedMedia(source, "video/mp4", 5, "a" * 64)), Storage()
    )
    with pytest.raises(ContentMediaAcquisitionNotFoundError):
        await service.execute(AcquireContentMediaAssetInput(CREATOR_ID, ASSET_ID))


@pytest.mark.asyncio
async def test_upload_failure_leaves_asset_referenced_and_removes_temporary_file(
    tmp_path: Path,
) -> None:
    source = tmp_path / "download"
    source.write_bytes(b"media")
    uow = Uow(referenced_asset())
    storage = UploadFailingStorage()
    service = AcquireContentMediaAsset(
        uow, Downloader(DownloadedMedia(source, "video/mp4", 5, "a" * 64)), storage
    )

    with pytest.raises(RuntimeError, match="upload failed"):
        await service.execute(AcquireContentMediaAssetInput(CREATOR_ID, ASSET_ID))

    assert uow.content_media_assets.asset is not None
    assert uow.content_media_assets.asset.acquisition_state == "referenced"
    assert storage.deleted == []
    assert not source.exists()


@pytest.mark.asyncio
async def test_external_work_runs_after_read_transaction_closes(tmp_path: Path) -> None:
    source = tmp_path / "download"
    source.write_bytes(b"media")
    uow = Uow(referenced_asset())

    class BoundaryDownloader(Downloader):
        async def download(self, source_url: str, media_kind: str) -> DownloadedMedia:
            assert not uow.active
            return await super().download(source_url, media_kind)

    class BoundaryStorage(Storage):
        async def put_object(self, key: str, source: Path, content_type: str) -> None:
            assert not uow.active
            await super().put_object(key, source, content_type)

    await AcquireContentMediaAsset(
        uow,
        BoundaryDownloader(DownloadedMedia(source, "video/mp4", 5, "a" * 64)),
        BoundaryStorage(),
    ).execute(AcquireContentMediaAssetInput(CREATOR_ID, ASSET_ID))


@pytest.mark.asyncio
async def test_source_rotation_rejects_old_bytes_and_compensates(tmp_path: Path) -> None:
    source = tmp_path / "download"
    source.write_bytes(b"media")
    uow = Uow(referenced_asset())

    class RotatingDownloader(Downloader):
        async def download(self, source_url: str, media_kind: str) -> DownloadedMedia:
            result = await super().download(source_url, media_kind)
            assert uow.content_media_assets.asset is not None
            uow.content_media_assets.asset = replace(
                uow.content_media_assets.asset,
                source_url="https://cdn.example/media",
                source_revision=3,
            )
            return result

    storage = Storage()
    with pytest.raises(StaleMediaReferenceError):
        await AcquireContentMediaAsset(
            uow,
            RotatingDownloader(DownloadedMedia(source, "video/mp4", 5, "a" * 64)),
            storage,
        ).execute(AcquireContentMediaAssetInput(CREATOR_ID, ASSET_ID))
    assert storage.deleted == storage.keys
    assert uow.content_media_assets.asset is not None
    assert uow.content_media_assets.asset.acquisition_state == "referenced"


@pytest.mark.asyncio
async def test_compensation_cleanup_failure_preserves_db_error_and_logs_safely(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    source = tmp_path / "download"
    source.write_bytes(b"media")
    database_error = RuntimeError("database transition failed")
    uow = Uow(referenced_asset(), commit_error=database_error)
    storage = DeleteFailingStorage()
    service = AcquireContentMediaAsset(
        uow, Downloader(DownloadedMedia(source, "video/mp4", 5, "a" * 64)), storage
    )

    with pytest.raises(RuntimeError) as raised:
        await service.execute(AcquireContentMediaAssetInput(CREATOR_ID, ASSET_ID))

    assert raised.value is database_error
    assert storage.deleted == storage.keys
    record = next(
        record
        for record in caplog.records
        if record.message == "media acquisition compensation failed"
    )
    assert record.__dict__["asset_id"] == str(ASSET_ID)
    assert record.__dict__["storage_key"] == storage.keys[0]
    assert "https://cdn.example/media" not in caplog.text
    assert not source.exists()


@pytest.mark.asyncio
async def test_ambiguous_commit_never_deletes_canonical_object(tmp_path: Path) -> None:
    source = tmp_path / "download"
    source.write_bytes(b"media")

    class AmbiguousCommitUow(Uow):
        async def __aenter__(self) -> "AmbiguousCommitUow":
            await super().__aenter__()
            return self

        async def commit(self) -> None:
            self.committed = True
            raise RuntimeError("commit acknowledgement lost")

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            traceback: TracebackType | None,
        ) -> None:
            self.active = False

    uow = AmbiguousCommitUow(referenced_asset())
    storage = Storage()
    with pytest.raises(RuntimeError, match="commit acknowledgement lost"):
        await AcquireContentMediaAsset(
            uow, Downloader(DownloadedMedia(source, "video/mp4", 5, "a" * 64)), storage
        ).execute(AcquireContentMediaAssetInput(CREATOR_ID, ASSET_ID))
    assert uow.content_media_assets.asset is not None
    assert uow.content_media_assets.asset.storage_key == storage.keys[0]
    assert storage.deleted == []


def referenced_asset() -> AcquirableContentMediaAsset:
    return AcquirableContentMediaAsset(
        ASSET_ID, CONTENT_ID, "https://cdn.example/media", "video", "referenced"
    )


@pytest.mark.asyncio
async def test_video_preview_is_optional_and_uses_already_downloaded_bytes(tmp_path: Path) -> None:
    source = tmp_path / "video"
    source.write_bytes(b"media")

    class Preview:
        async def create(self, path: Path) -> DownloadedMedia:
            assert path == source
            preview = tmp_path / "preview.jpg"
            preview.write_bytes(b"media")
            return DownloadedMedia(preview, "image/jpeg", 5, "b" * 64)

    uow, storage = Uow(referenced_asset()), Storage()
    downloader = Downloader(DownloadedMedia(source, "video/mp4", 5, "a" * 64))
    result = await AcquireContentMediaAsset(uow, downloader, storage, Preview()).execute(
        AcquireContentMediaAssetInput(CREATOR_ID, ASSET_ID)
    )
    assert result.acquisition_state == "stored"
    assert downloader.calls == 1
    assert len(uow.content_media_assets.preview_keys) == 1
    assert len(storage.keys) == 2
    assert not source.exists() and not (tmp_path / "preview.jpg").exists()


@pytest.mark.asyncio
async def test_video_survives_preview_failure(tmp_path: Path) -> None:
    source = tmp_path / "video"
    source.write_bytes(b"media")

    class Preview:
        async def create(self, path: Path) -> DownloadedMedia:
            raise ValueError("invalid frame")

    uow, storage = Uow(referenced_asset()), Storage()
    downloader = Downloader(DownloadedMedia(source, "video/mp4", 5, "a" * 64))
    result = await AcquireContentMediaAsset(uow, downloader, storage, Preview()).execute(
        AcquireContentMediaAssetInput(CREATOR_ID, ASSET_ID)
    )
    assert result.acquisition_state == "stored"
    assert len(storage.keys) == 1 and not storage.deleted
