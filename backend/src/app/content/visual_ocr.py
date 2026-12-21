"""Bounded Level 1 text observations from canonical stored video."""

import tempfile
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Protocol
from uuid import UUID

from app.content.media_measurements import (
    MediaMeasurementAssetInspector,
    StoredObjectMaterializer,
    VideoMeasurementAssetNotFoundError,
    VideoMeasurementAssetNotStoredError,
    VideoMeasurementCorruptMediaError,
    VideoMeasurementIntegrityError,
    VideoMeasurementWrongMediaKindError,
    VideoProbePort,
)

FRAME_SAMPLING_VERSION = 2
OCR_VERSION = 1
OCR_RUNTIME_ID = "tesseract-5.5.3-eng"
OCR_CONFIG_VERSION = "v1-psm3-max1920"
OCR_LANGUAGE = "eng"
MAX_DURATION_SECONDS = Decimal(180)
MAX_FRAMES = 30
MAX_FRAME_TEXT_CHARS = 2000
MAX_TOTAL_TEXT_CHARS = 30000
MAX_FRAME_TEXT_BYTES = 4000
MAX_TOTAL_TEXT_BYTES = 32000
_INTERVAL = Decimal(8)
_OFFSET = Decimal("0.1")
_END_MIN_GAP = Decimal(4)


@dataclass(frozen=True, kw_only=True)
class OcrFrameObservationV1:
    ordinal: int
    timestamp_seconds: str
    recognized_text: str


@dataclass(frozen=True, kw_only=True)
class VisualOcrResultV1:
    schema_version: int
    status: str
    asset_id: UUID
    content_item_id: UUID
    frame_sampling_version: int
    ocr_version: int
    ocr_runtime_id: str
    ocr_config_version: str
    language: str
    frames: tuple[OcrFrameObservationV1, ...]
    source_sha256: str | None = None


class VisualOcrPermanentError(Exception):
    pass


class VisualOcrConfigurationError(VisualOcrPermanentError):
    pass


class VisualOcrOutputError(VisualOcrPermanentError):
    pass


class VisualOcrTransientError(Exception):
    pass


class FrameExtractor(Protocol):
    async def extract(self, source: Path, timestamp: Decimal, destination: Path) -> None: ...


class FrameSamplingProbe(Protocol):
    async def timestamps(self, source: Path, duration: Decimal) -> tuple[Decimal, ...]: ...


class OpticalTextRecognizer(Protocol):
    async def validate(self) -> None: ...

    async def recognize(self, frame_path: Path) -> str: ...


def sample_timestamps(duration: Decimal) -> tuple[Decimal, ...]:
    """V1: 0.1s inset, 8s cadence, optional end inset with >=4s gap."""
    if not duration.is_finite() or duration <= 0 or duration > MAX_DURATION_SECONDS:
        raise VideoMeasurementCorruptMediaError("video duration is invalid or out of bounds")
    start = min(_OFFSET, duration / 2)
    end = duration - min(_OFFSET, duration / 2)
    values = [start]
    candidate = start + _INTERVAL
    while candidate < end and len(values) < MAX_FRAMES:
        values.append(candidate)
        candidate += _INTERVAL
    if end - values[-1] >= _END_MIN_GAP and len(values) < MAX_FRAMES:
        values.append(end)
    # FFmpeg receives decimal seconds with millisecond precision. Deduplicate after rounding.
    rounded = sorted(
        {
            quantized if quantized > 0 else value
            for value in values
            for quantized in (value.quantize(Decimal("0.001"), rounding=ROUND_DOWN),)
        }
    )
    return tuple(rounded)


def normalize_ocr_text(raw: str) -> str:
    return raw.replace("\r\n", "\n").replace("\r", "\n").strip()


class ObserveStoredVideoText:
    def __init__(
        self,
        inspector: MediaMeasurementAssetInspector,
        materializer: StoredObjectMaterializer,
        probe: VideoProbePort,
        extractor: FrameExtractor,
        recognizer: OpticalTextRecognizer,
        *,
        max_bytes: int,
        sampling_probe: FrameSamplingProbe | None = None,
    ) -> None:
        self._inspector = inspector
        self._materializer = materializer
        self._probe = probe
        self._extractor = extractor
        self._recognizer = recognizer
        self._max_bytes = max_bytes
        self._sampling_probe = sampling_probe

    async def execute(self, asset_id: UUID) -> VisualOcrResultV1:
        asset = await self._inspector.inspect(asset_id)
        if asset is None:
            raise VideoMeasurementAssetNotFoundError("content media asset was not found")
        if asset.acquisition_state != "stored":
            raise VideoMeasurementAssetNotStoredError("content media asset is not stored")
        if asset.media_kind != "video":
            raise VideoMeasurementWrongMediaKindError("visual OCR requires video media")
        if not asset.storage_key or asset.byte_size is None or not asset.sha256:
            raise VideoMeasurementIntegrityError("stored asset metadata is incomplete")
        frames: list[OcrFrameObservationV1] = []
        status = "observed"
        with tempfile.TemporaryDirectory(prefix="visual-ocr-") as directory:
            root = Path(directory)
            source = root / "source"
            downloaded = await self._materializer.download_to_file(
                asset.storage_key, source, max_bytes=self._max_bytes
            )
            if downloaded.byte_size != asset.byte_size or downloaded.sha256 != asset.sha256:
                raise VideoMeasurementIntegrityError("stored object does not match asset metadata")
            technical = await self._probe.inspect(source, asset_id=asset_id)
            if not technical.has_video_stream:
                status = "no_video"
            else:
                if technical.duration_seconds is None:
                    raise VideoMeasurementCorruptMediaError("video duration is unavailable")
                duration = Decimal(technical.duration_seconds)
                timestamps = (
                    await self._sampling_probe.timestamps(source, duration)
                    if self._sampling_probe is not None
                    else sample_timestamps(duration)
                )
                await self._recognizer.validate()
                total_chars = 0
                total_bytes = 0
                for ordinal, timestamp in enumerate(timestamps):
                    frame = root / f"frame-{ordinal:02d}.png"
                    await self._extractor.extract(source, timestamp, frame)
                    text = normalize_ocr_text(await self._recognizer.recognize(frame))
                    if len(text) > MAX_FRAME_TEXT_CHARS:
                        raise VisualOcrOutputError("per-frame OCR text limit exceeded")
                    frame_bytes = len(text.encode("utf-8"))
                    if frame_bytes > MAX_FRAME_TEXT_BYTES:
                        raise VisualOcrOutputError("per-frame OCR byte limit exceeded")
                    total_chars += len(text)
                    total_bytes += frame_bytes
                    if total_chars > MAX_TOTAL_TEXT_CHARS or total_bytes > MAX_TOTAL_TEXT_BYTES:
                        raise VisualOcrOutputError("total OCR text limit exceeded")
                    frames.append(
                        OcrFrameObservationV1(
                            ordinal=ordinal,
                            timestamp_seconds=format(timestamp, "f"),
                            recognized_text=text,
                        )
                    )
                    frame.unlink()
        return VisualOcrResultV1(
            schema_version=1,
            status=status,
            asset_id=asset_id,
            content_item_id=asset.content_item_id,
            frame_sampling_version=2 if self._sampling_probe is not None else 1,
            ocr_version=OCR_VERSION,
            ocr_runtime_id=OCR_RUNTIME_ID,
            ocr_config_version=OCR_CONFIG_VERSION,
            language=OCR_LANGUAGE,
            frames=tuple(frames),
            source_sha256=asset.sha256,
        )
