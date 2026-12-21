"""Provider-neutral contracts for deterministic stored-video measurement."""

import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True, kw_only=True)
class StoredMediaAssetMetadata:
    asset_id: UUID
    content_item_id: UUID
    acquisition_state: str
    media_kind: str
    storage_key: str | None
    content_type: str | None
    byte_size: int | None
    sha256: str | None
    duration_seconds: str | None


class MediaMeasurementAssetInspector(Protocol):
    async def inspect(self, asset_id: UUID) -> StoredMediaAssetMetadata | None: ...


@dataclass(frozen=True, kw_only=True)
class MaterializedStoredObject:
    byte_size: int
    sha256: str


@dataclass(frozen=True, kw_only=True)
class VideoTechnicalMeasurementV1:
    """Versioned observations produced by one ffprobe invocation."""

    schema_version: int
    asset_id: UUID
    duration_seconds: str | None
    width: int | None
    height: int | None
    frame_rate: str | None
    has_video_stream: bool
    has_audio_stream: bool


@dataclass(frozen=True, kw_only=True)
class VideoCutMeasurementV1:
    """Versioned hard-cut boundaries from deterministic FFmpeg scene detection."""

    schema_version: int
    asset_id: UUID
    cut_count: int
    cuts_per_minute: str | None
    cut_timestamps_seconds: tuple[str, ...] = ()


class StoredObjectMaterializer(Protocol):
    async def download_to_file(
        self, storage_key: str, destination: Path, *, max_bytes: int
    ) -> MaterializedStoredObject: ...


class VideoProbePort(Protocol):
    async def inspect(self, local_path: Path, *, asset_id: UUID) -> VideoTechnicalMeasurementV1: ...


class VideoCutDetectorPort(Protocol):
    async def detect(
        self,
        local_path: Path,
        *,
        asset_id: UUID,
        duration_seconds: str | None,
        has_video_stream: bool,
    ) -> VideoCutMeasurementV1: ...


class VideoMeasurementError(Exception):
    """Base error for stored-video measurement."""


class VideoMeasurementPermanentError(VideoMeasurementError):
    """Deterministic input, integrity, or media error; never retry it."""


class VideoMeasurementTransientError(VideoMeasurementError):
    """Potentially temporary storage or process infrastructure failure."""


class VideoMeasurementAssetNotFoundError(VideoMeasurementPermanentError):
    pass


class VideoMeasurementAssetNotStoredError(VideoMeasurementPermanentError):
    pass


class VideoMeasurementWrongMediaKindError(VideoMeasurementPermanentError):
    pass


class VideoMeasurementIntegrityError(VideoMeasurementPermanentError):
    pass


class VideoMeasurementCorruptMediaError(VideoMeasurementPermanentError):
    pass


class MeasureStoredVideoTechnicalMetadata:
    """Materialize, verify, and measure one stored VIDEO asset without mutating it."""

    def __init__(
        self,
        inspector: MediaMeasurementAssetInspector,
        materializer: StoredObjectMaterializer,
        probe: VideoProbePort,
        cut_detector: VideoCutDetectorPort,
        *,
        max_bytes: int,
    ) -> None:
        self._inspector = inspector
        self._materializer = materializer
        self._probe = probe
        self._cut_detector = cut_detector
        self._max_bytes = max_bytes

    async def execute(
        self, asset_id: UUID
    ) -> tuple[StoredMediaAssetMetadata, VideoTechnicalMeasurementV1, VideoCutMeasurementV1]:
        asset = await self._inspector.inspect(asset_id)
        if asset is None:
            raise VideoMeasurementAssetNotFoundError("content media asset was not found")
        if asset.acquisition_state != "stored":
            raise VideoMeasurementAssetNotStoredError("content media asset is not stored")
        if asset.media_kind != "video":
            raise VideoMeasurementWrongMediaKindError("technical video measurement requires video")
        if (
            asset.storage_key is None
            or asset.byte_size is None
            or asset.sha256 is None
            or asset.byte_size < 0
        ):
            raise VideoMeasurementIntegrityError("stored asset metadata is incomplete")
        with tempfile.TemporaryDirectory(prefix="video-measurement-") as directory:
            local_path = Path(directory) / "media"
            downloaded = await self._materializer.download_to_file(
                asset.storage_key, local_path, max_bytes=self._max_bytes
            )
            if downloaded.byte_size != asset.byte_size or downloaded.sha256 != asset.sha256:
                raise VideoMeasurementIntegrityError(
                    "stored object does not match asset integrity metadata"
                )
            technical_measurement = await self._probe.inspect(local_path, asset_id=asset.asset_id)
            cut_measurement = await self._cut_detector.detect(
                local_path,
                asset_id=asset.asset_id,
                duration_seconds=technical_measurement.duration_seconds,
                has_video_stream=technical_measurement.has_video_stream,
            )
        return asset, technical_measurement, cut_measurement
