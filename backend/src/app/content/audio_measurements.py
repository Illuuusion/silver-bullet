"""Deterministic observations of the first audio stream in stored video."""

import tempfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Protocol
from uuid import UUID

from app.content.media_measurements import (
    MediaMeasurementAssetInspector,
    StoredMediaAssetMetadata,
    StoredObjectMaterializer,
    VideoMeasurementAssetNotFoundError,
    VideoMeasurementAssetNotStoredError,
    VideoMeasurementIntegrityError,
    VideoMeasurementWrongMediaKindError,
)

MAX_AUDIO_DURATION_SECONDS = Decimal(180)


@dataclass(frozen=True, kw_only=True)
class AudioTechnicalMeasurementV1:
    schema_version: int
    asset_id: UUID
    audio_duration_seconds: str | None
    rms_dbfs: str | None
    peak_dbfs: str | None
    silence_fraction: str | None
    active_audio_fraction: str | None


class AudioAnalyzerPort(Protocol):
    async def analyze(self, local_path: Path, *, asset_id: UUID) -> AudioTechnicalMeasurementV1: ...


class MeasureStoredAudioTechnicalMetadata:
    def __init__(
        self,
        inspector: MediaMeasurementAssetInspector,
        materializer: StoredObjectMaterializer,
        analyzer: AudioAnalyzerPort,
        *,
        max_bytes: int,
    ) -> None:
        self._inspector = inspector
        self._materializer = materializer
        self._analyzer = analyzer
        self._max_bytes = max_bytes

    async def execute(
        self, asset_id: UUID
    ) -> tuple[StoredMediaAssetMetadata, AudioTechnicalMeasurementV1]:
        asset = await self._inspector.inspect(asset_id)
        if asset is None:
            raise VideoMeasurementAssetNotFoundError("content media asset was not found")
        if asset.acquisition_state != "stored":
            raise VideoMeasurementAssetNotStoredError("content media asset is not stored")
        if asset.media_kind != "video":
            raise VideoMeasurementWrongMediaKindError("audio measurement requires stored video")
        if (
            asset.storage_key is None
            or asset.byte_size is None
            or asset.sha256 is None
            or asset.byte_size < 0
        ):
            raise VideoMeasurementIntegrityError("stored asset metadata is incomplete")
        with tempfile.TemporaryDirectory(prefix="audio-measurement-") as directory:
            local_path = Path(directory) / "media"
            downloaded = await self._materializer.download_to_file(
                asset.storage_key, local_path, max_bytes=self._max_bytes
            )
            if downloaded.byte_size != asset.byte_size or downloaded.sha256 != asset.sha256:
                raise VideoMeasurementIntegrityError(
                    "stored object does not match asset integrity metadata"
                )
            result = await self._analyzer.analyze(local_path, asset_id=asset_id)
        return asset, result


def unavailable_audio(asset_id: UUID) -> AudioTechnicalMeasurementV1:
    return AudioTechnicalMeasurementV1(
        schema_version=1,
        asset_id=asset_id,
        audio_duration_seconds=None,
        rms_dbfs=None,
        peak_dbfs=None,
        silence_fraction=None,
        active_audio_fraction=None,
    )
