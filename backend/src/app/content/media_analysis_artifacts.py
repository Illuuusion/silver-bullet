"""Typed persistence contracts for successful Level-1 stored-media analyses."""

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from app.content.audio_measurements import AudioTechnicalMeasurementV1
from app.content.media_measurements import VideoCutMeasurementV1, VideoTechnicalMeasurementV1
from app.content.visual_ocr import (
    MAX_FRAME_TEXT_BYTES,
    MAX_FRAME_TEXT_CHARS,
    MAX_FRAMES,
    MAX_TOTAL_TEXT_BYTES,
    MAX_TOTAL_TEXT_CHARS,
    OcrFrameObservationV1,
    VisualOcrResultV1,
)

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_RATIONAL = re.compile(r"[1-9][0-9]*/[1-9][0-9]*\Z")


class MediaAnalysisValidationError(ValueError):
    pass


class MediaAnalysisSourceChangedError(ValueError):
    pass


class MediaAnalysisIdentityConflictError(ValueError):
    pass


@dataclass(frozen=True, kw_only=True)
class VideoAnalysisInput:
    source_revision: int | None = None
    source_sha256: str
    measurement_version: int
    config_version: str
    technical: VideoTechnicalMeasurementV1
    cuts: VideoCutMeasurementV1


@dataclass(frozen=True, kw_only=True)
class AudioAnalysisInput:
    source_revision: int | None = None
    source_sha256: str
    measurement_version: int
    config_version: str
    measured: AudioTechnicalMeasurementV1


@dataclass(frozen=True, kw_only=True)
class VisualOcrAnalysisInput:
    source_revision: int | None = None
    source_sha256: str
    result: VisualOcrResultV1


@dataclass(frozen=True, kw_only=True)
class VideoAnalysisRecord:
    id: UUID
    media_asset_id: UUID
    source_sha256: str
    schema_version: int
    measurement_version: int
    config_version: str
    status: str
    duration_seconds: Decimal | None
    width: int | None
    height: int | None
    frame_rate: str | None
    has_video_stream: bool
    has_audio_stream: bool
    cut_count: int
    cuts_per_minute: Decimal | None
    created_at: datetime
    cut_timestamps_seconds: tuple[Decimal, ...] = ()


@dataclass(frozen=True, kw_only=True)
class AudioAnalysisRecord:
    id: UUID
    media_asset_id: UUID
    source_sha256: str
    schema_version: int
    measurement_version: int
    config_version: str
    status: str
    audio_duration_seconds: Decimal | None
    rms_dbfs: Decimal | None
    peak_dbfs: Decimal | None
    silence_fraction: Decimal | None
    active_audio_fraction: Decimal | None
    created_at: datetime


@dataclass(frozen=True, kw_only=True)
class VisualOcrFrameRecord:
    ordinal: int
    requested_timestamp_seconds: Decimal
    recognized_text: str


@dataclass(frozen=True, kw_only=True)
class VisualOcrAnalysisRecord:
    id: UUID
    media_asset_id: UUID
    source_sha256: str
    schema_version: int
    frame_sampling_version: int
    ocr_version: int
    ocr_runtime_id: str
    ocr_config_version: str
    language: str
    status: str
    frames: tuple[VisualOcrFrameRecord, ...]
    created_at: datetime


class MediaAnalysisWriteRepository(Protocol):
    async def persist_video(self, data: VideoAnalysisInput) -> VideoAnalysisRecord: ...
    async def persist_audio(self, data: AudioAnalysisInput) -> AudioAnalysisRecord: ...
    async def persist_ocr(self, data: VisualOcrAnalysisInput) -> VisualOcrAnalysisRecord: ...


class MediaAnalysisUnitOfWork(Protocol):
    @property
    def analyses(self) -> MediaAnalysisWriteRepository: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...
    async def commit(self) -> None: ...


class PersistLevelOneMediaAnalyses:
    """Commit already computed observations in a short transaction."""

    def __init__(self, uow: MediaAnalysisUnitOfWork) -> None:
        self._uow = uow

    async def video(self, data: VideoAnalysisInput) -> VideoAnalysisRecord:
        validate_video(data)
        async with self._uow:
            result = await self._uow.analyses.persist_video(data)
            await self._uow.commit()
        return result

    async def audio(self, data: AudioAnalysisInput) -> AudioAnalysisRecord:
        validate_audio(data)
        async with self._uow:
            result = await self._uow.analyses.persist_audio(data)
            await self._uow.commit()
        return result

    async def ocr(self, data: VisualOcrAnalysisInput) -> VisualOcrAnalysisRecord:
        validate_ocr(data)
        async with self._uow:
            result = await self._uow.analyses.persist_ocr(data)
            await self._uow.commit()
        return result


def _source(value: str) -> None:
    if _SHA256.fullmatch(value) is None:
        raise MediaAnalysisValidationError("source_sha256 must be lowercase SHA-256")


def _version(value: int) -> None:
    if isinstance(value, bool) or value < 1:
        raise MediaAnalysisValidationError("version must be positive")


def _name(value: str, limit: int) -> None:
    if not value or not value.strip() or len(value) > limit:
        raise MediaAnalysisValidationError("provenance value is missing or too long")


def decimal_value(value: str | None, *, nonnegative: bool = False) -> Decimal | None:
    if value is None:
        return None
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError) as error:
        raise MediaAnalysisValidationError("invalid decimal observation") from error
    if not parsed.is_finite() or (nonnegative and parsed < 0):
        raise MediaAnalysisValidationError("invalid decimal observation")
    return parsed


def validate_video(data: VideoAnalysisInput) -> None:
    _source(data.source_sha256)
    _version(data.measurement_version)
    _name(data.config_version, 64)
    technical, cuts = data.technical, data.cuts
    if (
        technical.asset_id != cuts.asset_id
        or technical.schema_version != 1
        or cuts.schema_version != 1
    ):
        raise MediaAnalysisValidationError("video result identity or schema is inconsistent")
    duration = decimal_value(technical.duration_seconds, nonnegative=True)
    rate = decimal_value(cuts.cuts_per_minute, nonnegative=True)
    timestamps: list[Decimal] = []
    for value in cuts.cut_timestamps_seconds:
        timestamp = decimal_value(value, nonnegative=True)
        if timestamp is None:
            raise MediaAnalysisValidationError("cut timestamp is missing")
        timestamps.append(timestamp)
    if data.measurement_version >= 3 and cuts.cut_count != len(timestamps):
        raise MediaAnalysisValidationError("cut count and timestamps disagree")
    if data.measurement_version < 3 and timestamps:
        raise MediaAnalysisValidationError("cut timestamps require video measurement version 3")
    if any(timestamps[index] <= timestamps[index - 1] for index in range(1, len(timestamps))) or (
        duration is not None and any(value > duration for value in timestamps)
    ):
        raise MediaAnalysisValidationError("cut timestamp sequence is invalid")
    if (
        isinstance(cuts.cut_count, bool)
        or cuts.cut_count < 0
        or (technical.width is not None and technical.width <= 0)
        or (technical.height is not None and technical.height <= 0)
        or (technical.frame_rate is not None and _RATIONAL.fullmatch(technical.frame_rate) is None)
        or (duration is None or duration <= 0)
        and rate is not None
        or (technical.has_video_stream and rate is None and duration is not None and duration > 0)
        or (
            not technical.has_video_stream
            and (
                technical.width is not None
                or technical.height is not None
                or technical.frame_rate is not None
                or cuts.cut_count != 0
                or rate is not None
            )
        )
    ):
        raise MediaAnalysisValidationError("video result shape is inconsistent")


def validate_audio(data: AudioAnalysisInput) -> None:
    _source(data.source_sha256)
    _version(data.measurement_version)
    _name(data.config_version, 64)
    value = data.measured
    if value.schema_version != 1:
        raise MediaAnalysisValidationError("audio schema is unsupported")
    duration = decimal_value(value.audio_duration_seconds, nonnegative=True)
    rms = decimal_value(value.rms_dbfs)
    peak = decimal_value(value.peak_dbfs)
    silence = decimal_value(value.silence_fraction, nonnegative=True)
    active = decimal_value(value.active_audio_fraction, nonnegative=True)
    if duration is None:
        if any(item is not None for item in (rms, peak, silence, active)):
            raise MediaAnalysisValidationError("no_audio must have no scalar measurements")
    elif (
        duration <= 0
        or silence is None
        or active is None
        or silence > 1
        or active > 1
        or abs(silence + active - 1) > Decimal("0.000000000000000000000000001")
        or ((rms is None) != (peak is None))
        or (rms is None and silence != 1)
    ):
        raise MediaAnalysisValidationError("observed audio shape is inconsistent")


def validate_ocr(data: VisualOcrAnalysisInput) -> None:
    _source(data.source_sha256)
    value = data.result
    for version in (value.schema_version, value.frame_sampling_version, value.ocr_version):
        _version(version)
    _name(value.ocr_runtime_id, 255)
    _name(value.ocr_config_version, 64)
    _name(value.language, 32)
    if value.schema_version != 1 or value.status not in ("observed", "no_video"):
        raise MediaAnalysisValidationError("OCR result schema or status is unsupported")
    if (value.status == "no_video" and value.frames) or (
        value.status == "observed" and not value.frames
    ):
        raise MediaAnalysisValidationError("OCR frames do not match successful status")
    if len(value.frames) > MAX_FRAMES:
        raise MediaAnalysisValidationError("OCR frame count exceeds the Stage 8 limit")
    previous = Decimal(-1)
    total_chars = 0
    total_bytes = 0
    for index, frame in enumerate(value.frames):
        timestamp = decimal_value(frame.timestamp_seconds, nonnegative=True)
        if frame.ordinal != index or timestamp is None or timestamp <= previous:
            raise MediaAnalysisValidationError("OCR frame sequence is invalid")
        frame_chars = len(frame.recognized_text)
        try:
            frame_bytes = len(frame.recognized_text.encode("utf-8"))
        except UnicodeEncodeError as error:
            raise MediaAnalysisValidationError("OCR text is not valid UTF-8") from error
        if frame_chars > MAX_FRAME_TEXT_CHARS or frame_bytes > MAX_FRAME_TEXT_BYTES:
            raise MediaAnalysisValidationError("per-frame OCR text limit exceeded")
        total_chars += frame_chars
        total_bytes += frame_bytes
        if total_chars > MAX_TOTAL_TEXT_CHARS or total_bytes > MAX_TOTAL_TEXT_BYTES:
            raise MediaAnalysisValidationError("total OCR text limit exceeded")
        previous = timestamp


def ocr_frames(frames: tuple[OcrFrameObservationV1, ...]) -> tuple[VisualOcrFrameRecord, ...]:
    return tuple(
        VisualOcrFrameRecord(
            ordinal=frame.ordinal,
            requested_timestamp_seconds=Decimal(frame.timestamp_seconds),
            recognized_text=frame.recognized_text,
        )
        for frame in frames
    )
