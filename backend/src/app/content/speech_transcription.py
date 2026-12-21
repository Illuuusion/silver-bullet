"""Provider-neutral contracts for transcription of canonical stored media."""

import tempfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Protocol
from uuid import UUID

from app.content.media_measurements import (
    MediaMeasurementAssetInspector,
    StoredObjectMaterializer,
    VideoMeasurementIntegrityError,
)
from app.content.transcripts import (
    GeneratedTranscriptArtifactV1,
    GeneratedTranscriptInput,
    RegisterGeneratedTranscript,
    TranscriptSegmentV1,
)

STT_VERSION = 1
MODEL_ID = "whisper.cpp-tiny.en"
CONFIG_VERSION = "v1-sns-cpu"
MAX_STT_DURATION_SECONDS = Decimal(180)


@dataclass(frozen=True, kw_only=True)
class SpeechSegment:
    start_seconds: Decimal
    end_seconds: Decimal
    text: str


@dataclass(frozen=True, kw_only=True)
class SpeechTranscriptResult:
    language: str | None
    full_text: str
    segments: tuple[SpeechSegment, ...]
    input_duration_seconds: Decimal | None = None


@dataclass(frozen=True, kw_only=True)
class AudioInspection:
    has_audio: bool
    duration_seconds: Decimal | None


@dataclass(frozen=True, kw_only=True)
class TranscriptionOutcome:
    status: str
    asset_id: UUID
    transcript_id: UUID | None
    language: str | None
    segment_count: int


class SpeechTranscriptionPermanentError(Exception):
    pass


class SpeechTranscriptionTransientError(Exception):
    pass


class SpeechTranscriptionAssetError(SpeechTranscriptionPermanentError):
    pass


class SpeechTranscriptionDurationError(SpeechTranscriptionPermanentError):
    pass


class AudioInspector(Protocol):
    async def inspect(self, path: Path, asset_id: UUID) -> AudioInspection: ...


class AudioExtractor(Protocol):
    async def extract(self, source: Path, destination: Path) -> None: ...


class SpeechTranscriber(Protocol):
    async def transcribe(self, audio_path: Path, output_prefix: Path) -> SpeechTranscriptResult: ...


class ExistingTranscriptReader(Protocol):
    async def get_generated(
        self, asset_id: UUID, stt_version: int, model_id: str, config_version: str
    ) -> GeneratedTranscriptArtifactV1 | None: ...


class TranscribeStoredMedia:
    def __init__(
        self,
        inspector: MediaMeasurementAssetInspector,
        reader: ExistingTranscriptReader,
        materializer: StoredObjectMaterializer,
        audio_inspector: AudioInspector,
        extractor: AudioExtractor,
        transcriber: SpeechTranscriber,
        registrar: RegisterGeneratedTranscript,
        *,
        max_bytes: int,
    ) -> None:
        self._inspector = inspector
        self._reader = reader
        self._materializer = materializer
        self._audio_inspector = audio_inspector
        self._extractor = extractor
        self._transcriber = transcriber
        self._registrar = registrar
        self._max_bytes = max_bytes

    async def execute(
        self,
        asset_id: UUID,
        *,
        source_revision: int | None = None,
        source_sha256: str | None = None,
    ) -> TranscriptionOutcome:
        asset = await self._inspector.inspect(asset_id)
        if (
            asset is None
            or asset.acquisition_state != "stored"
            or asset.media_kind not in {"video", "audio"}
        ):
            raise SpeechTranscriptionAssetError("asset is absent or ineligible for transcription")
        if not asset.storage_key or asset.byte_size is None or not asset.sha256:
            raise VideoMeasurementIntegrityError("stored asset metadata is incomplete")
        existing = await self._reader.get_generated(asset_id, STT_VERSION, MODEL_ID, CONFIG_VERSION)
        if existing is not None:
            return _outcome("already_completed", asset_id, existing)
        with tempfile.TemporaryDirectory(prefix="content-transcription-") as directory:
            root = Path(directory)
            source = root / "source"
            downloaded = await self._materializer.download_to_file(
                asset.storage_key, source, max_bytes=self._max_bytes
            )
            if downloaded.byte_size != asset.byte_size or downloaded.sha256 != asset.sha256:
                raise VideoMeasurementIntegrityError("stored object does not match asset metadata")
            inspection = await self._audio_inspector.inspect(source, asset_id)
            if inspection.duration_seconds is None or inspection.duration_seconds <= 0:
                raise SpeechTranscriptionDurationError("media duration is unavailable or invalid")
            if inspection.duration_seconds > MAX_STT_DURATION_SECONDS:
                raise SpeechTranscriptionDurationError("media exceeds STT duration limit")
            if not inspection.has_audio:
                return TranscriptionOutcome(
                    status="no_audio",
                    asset_id=asset_id,
                    transcript_id=None,
                    language=None,
                    segment_count=0,
                )
            audio = root / "audio.wav"
            await self._extractor.extract(source, audio)
            result = await self._transcriber.transcribe(audio, root / "transcript")
            if result.input_duration_seconds is None:
                raise SpeechTranscriptionPermanentError("speech output omits inference duration")
        generated = GeneratedTranscriptInput(
            input_duration_seconds=result.input_duration_seconds,
            source_revision=source_revision,
            media_source_sha256=source_sha256,
            asset_id=asset_id,
            stt_version=STT_VERSION,
            model_id=MODEL_ID,
            config_version=CONFIG_VERSION,
            language=result.language,
            text=result.full_text,
            segments=tuple(
                TranscriptSegmentV1(
                    ordinal=ordinal,
                    start_seconds=segment.start_seconds,
                    end_seconds=segment.end_seconds,
                    text=segment.text,
                )
                for ordinal, segment in enumerate(result.segments)
            ),
        )
        artifact = await self._registrar.execute(generated)
        return _outcome("transcribed", asset_id, artifact)


def _outcome(
    status: str, asset_id: UUID, artifact: GeneratedTranscriptArtifactV1
) -> TranscriptionOutcome:
    return TranscriptionOutcome(
        status=status,
        asset_id=asset_id,
        transcript_id=artifact.transcript.id,
        language=artifact.transcript.language,
        segment_count=len(artifact.segments),
    )
