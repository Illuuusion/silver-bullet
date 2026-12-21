"""Bounded local FFmpeg and whisper.cpp adapters for stored-media speech."""

import asyncio
import json
import os
import re
import shutil
import wave
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import cast
from uuid import UUID

from app.content.speech_transcription import (
    CONFIG_VERSION,
    MODEL_ID,
    STT_VERSION,
    AudioInspection,
    SpeechSegment,
    SpeechTranscriptionPermanentError,
    SpeechTranscriptionTransientError,
    SpeechTranscriptResult,
)
from app.infrastructure.media_execution import media_process_command, media_process_environment
from app.infrastructure.video_probe import FfprobeVideoProbe

TINY_EN_SHA256 = "921e4cf8686fdd993dcd081a5da5b6c365bfde1162e72b08d75ac75289920b1f"
_MAX_DIAGNOSTIC_BYTES = 65_536
_TIMESTAMP = re.compile(r"^(\d{2}):(\d{2}):(\d{2}),(\d{3})$")
_DECODE_FAILURES = (
    "invalid data found",
    "error while decoding",
    "decoder not found",
    "moov atom not found",
)


class SpeechRuntimeConfigurationError(SpeechTranscriptionPermanentError):
    pass


class SpeechRuntimeOutputError(SpeechTranscriptionPermanentError):
    pass


class SpeechTimingContractError(SpeechRuntimeOutputError):
    """Unmodified model timing cannot describe an interval in the inference input."""

    def __init__(self, ordinal: int, start: Decimal, end: Decimal, duration: Decimal) -> None:
        super().__init__("speech timing exceeds input samples or is unordered")
        # Structural diagnostics only: never retain generated text in failure details.
        self.ordinal = ordinal
        self.raw_start_seconds = start
        self.raw_end_seconds = end
        self.input_duration_seconds = duration

    def safe_diagnostics(self) -> dict[str, str | int]:
        return {
            "segment_ordinal": self.ordinal,
            "raw_start_seconds": str(self.raw_start_seconds),
            "raw_end_seconds": str(self.raw_end_seconds),
            "input_duration_seconds": str(self.input_duration_seconds),
            "stt_version": STT_VERSION,
            "model_id": MODEL_ID,
            "config_version": CONFIG_VERSION,
            "model_sha256": TINY_EN_SHA256,
        }


class SpeechMediaDecodeError(SpeechTranscriptionPermanentError):
    pass


async def run_bounded_process(
    executable: str, *arguments: str, timeout: float
) -> tuple[int, bytes, bytes]:
    try:
        process = await asyncio.create_subprocess_exec(
            *media_process_command(executable, *arguments),
            env=media_process_environment(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as error:
        raise SpeechTranscriptionTransientError("media process could not start") from error

    async def drain(stream: asyncio.StreamReader | None) -> bytes:
        if stream is None:
            return b""
        retained = bytearray()
        while chunk := await stream.read(65_536):
            retained.extend(chunk[: max(0, _MAX_DIAGNOSTIC_BYTES - len(retained))])
        return bytes(retained)

    stdout_task = asyncio.create_task(drain(process.stdout))
    stderr_task = asyncio.create_task(drain(process.stderr))
    try:
        stdout, stderr, exit_code = await asyncio.wait_for(
            asyncio.gather(stdout_task, stderr_task, process.wait()), timeout
        )
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 1)
            except TimeoutError:
                process.kill()
                await process.wait()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        raise
    except Exception as error:
        if process.returncode is None:
            process.kill()
            await process.wait()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        raise SpeechTranscriptionTransientError("media process output could not be read") from error
    return exit_code, stdout, stderr


class StoredMediaAudioInspector:
    def __init__(self, timeout_seconds: float = 45) -> None:
        self._probe = FfprobeVideoProbe(timeout_seconds=timeout_seconds)

    async def inspect(self, path: Path, asset_id: UUID) -> AudioInspection:
        technical = await self._probe.inspect(path, asset_id=asset_id)
        return AudioInspection(
            has_audio=technical.has_audio_stream,
            duration_seconds=(
                Decimal(technical.duration_seconds)
                if technical.duration_seconds is not None
                else None
            ),
        )


class FfmpegAudioExtractor:
    def __init__(self, timeout_seconds: float = 60) -> None:
        self._timeout = timeout_seconds

    async def extract(self, source: Path, destination: Path) -> None:
        try:
            exit_code, _, stderr = await run_bounded_process(
                "ffmpeg",
                "-protocol_whitelist",
                "file,pipe",
                "-threads",
                "1",
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(source),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                "-f",
                "wav",
                str(destination),
                timeout=self._timeout,
            )
        except TimeoutError as error:
            raise SpeechTranscriptionTransientError("audio extraction timed out") from error
        if exit_code != 0:
            diagnostics = stderr.decode("utf-8", errors="replace").lower()
            if any(marker in diagnostics for marker in _DECODE_FAILURES):
                raise SpeechMediaDecodeError("stored media audio could not be decoded")
            raise SpeechTranscriptionTransientError("audio extraction failed")
        try:
            with wave.open(str(destination), "rb") as audio:
                if (
                    audio.getnframes() < 1
                    or audio.getnchannels() != 1
                    or audio.getframerate() != 16000
                    or audio.getsampwidth() != 2
                ):
                    raise SpeechMediaDecodeError("normalized audio has no valid samples")
        except (OSError, EOFError, wave.Error) as error:
            raise SpeechMediaDecodeError("normalized audio is invalid") from error


class WhisperCppTranscriber:
    def __init__(self, executable: str, model_path: Path, timeout_seconds: float = 300) -> None:
        resolved = shutil.which(executable)
        if resolved is None or not os.access(resolved, os.X_OK):
            raise SpeechRuntimeConfigurationError("whisper executable is unavailable")
        if not model_path.is_file():
            raise SpeechRuntimeConfigurationError("configured STT model is unavailable")
        digest = sha256()
        with model_path.open("rb") as artifact:
            while chunk := artifact.read(1024 * 1024):
                digest.update(chunk)
        if digest.hexdigest() != TINY_EN_SHA256:
            raise SpeechRuntimeConfigurationError("configured STT model checksum differs")
        self._executable = resolved
        self._model_path = model_path
        self._timeout = timeout_seconds

    async def transcribe(self, audio_path: Path, output_prefix: Path) -> SpeechTranscriptResult:
        duration = inspect_inference_audio_duration(audio_path)
        try:
            exit_code, _, _ = await run_bounded_process(
                self._executable,
                "-ng",
                "-sns",
                "-m",
                str(self._model_path),
                "-f",
                str(audio_path),
                "-oj",
                "-of",
                str(output_prefix),
                timeout=self._timeout,
            )
        except TimeoutError as error:
            raise SpeechTranscriptionTransientError("speech inference timed out") from error
        if exit_code != 0:
            raise SpeechTranscriptionTransientError("speech inference process failed")
        output = output_prefix.with_suffix(".json")
        try:
            if output.stat().st_size > 1_000_000:
                raise SpeechRuntimeOutputError("speech JSON exceeds safe limit")
            payload = json.loads(output.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise SpeechRuntimeOutputError("speech JSON is missing or malformed") from error
        result = parse_whisper_json(payload)
        validate_speech_timing(result, duration)
        return replace(result, input_duration_seconds=duration)


def inspect_inference_audio_duration(audio_path: Path) -> Decimal:
    """Read the exact CLI input, including checking the PCM data against its header."""
    try:
        with wave.open(str(audio_path), "rb") as audio:
            if (
                audio.getframerate() != 16000
                or audio.getnchannels() != 1
                or audio.getsampwidth() != 2
                or audio.getcomptype() != "NONE"
                or audio.getnframes() < 1
            ):
                raise SpeechRuntimeOutputError("speech input has invalid PCM format or duration")
            expected_bytes = audio.getnframes() * 2
            actual_bytes = 0
            while chunk := audio.readframes(32_768):
                actual_bytes += len(chunk)
            if actual_bytes != expected_bytes:
                raise SpeechRuntimeOutputError("speech input PCM data differs from sample header")
            return Decimal(audio.getnframes()) / audio.getframerate()
    except (OSError, EOFError, wave.Error) as error:
        raise SpeechRuntimeOutputError("speech input sample timing is unavailable") from error


def validate_speech_timing(result: SpeechTranscriptResult, duration: Decimal) -> None:
    """Model timestamp predictions must fit actual input samples; never clamp them."""
    if not duration.is_finite() or duration <= 0:
        raise SpeechRuntimeOutputError("speech input duration is not finite and positive")
    previous_end = Decimal(0)
    for ordinal, segment in enumerate(result.segments):
        start, end = segment.start_seconds, segment.end_seconds
        if (
            not start.is_finite()
            or not end.is_finite()
            or not previous_end <= start < end <= duration
        ):
            raise SpeechTimingContractError(ordinal, start, end, duration)
        previous_end = end


def parse_whisper_json(payload: object, *, multilingual: bool = False) -> SpeechTranscriptResult:
    if not isinstance(payload, dict):
        raise SpeechRuntimeOutputError("speech output is not an object")
    body = cast(dict[str, object], payload)
    transcription = body.get("transcription")
    params = body.get("params")
    result = body.get("result")
    if (
        not isinstance(transcription, list)
        or not isinstance(params, dict)
        or not isinstance(result, dict)
    ):
        raise SpeechRuntimeOutputError("speech output omits required fields")
    params = cast(dict[str, object], params)
    result = cast(dict[str, object], result)
    language = result.get("language")
    if params.get("translate") is not False:
        raise SpeechRuntimeOutputError("speech output has unexpected language or translation")
    if multilingual:
        if (
            not isinstance(language, str)
            or re.fullmatch(r"[a-z]{2,3}", language) is None
            or params.get("language") not in {"auto", language}
        ):
            raise SpeechRuntimeOutputError("detected speech language unavailable")
    elif params.get("language") != "en" or language != "en":
        raise SpeechRuntimeOutputError("speech output has unexpected model language")
    segments: list[SpeechSegment] = []
    previous_end = Decimal(0)
    for raw in cast(list[object], transcription):
        if not isinstance(raw, dict):
            raise SpeechRuntimeOutputError("speech segment is invalid")
        raw = cast(dict[str, object], raw)
        timestamp = raw.get("timestamps")
        offsets = raw.get("offsets")
        text = raw.get("text")
        if (
            not isinstance(timestamp, dict)
            or not isinstance(offsets, dict)
            or not isinstance(text, str)
        ):
            raise SpeechRuntimeOutputError("speech segment omits required fields")
        timestamp = cast(dict[str, object], timestamp)
        offsets = cast(dict[str, object], offsets)
        start = _seconds(timestamp.get("from"))
        end = _seconds(timestamp.get("to"))
        if (
            start < previous_end
            or end < start
            or end >= Decimal("10000000")
            or offsets.get("from") != int(start * 1000)
            or offsets.get("to") != int(end * 1000)
            or not text.strip()
            or text.strip() == "[BLANK_AUDIO]"
        ):
            raise SpeechRuntimeOutputError("speech segment violates transcript contract")
        segments.append(SpeechSegment(start_seconds=start, end_seconds=end, text=text.strip()))
        previous_end = end
    return SpeechTranscriptResult(
        language=cast(str, language) if segments else None,
        full_text=" ".join(segment.text for segment in segments),
        segments=tuple(segments),
    )


def _seconds(value: object) -> Decimal:
    if not isinstance(value, str) or (match := _TIMESTAMP.fullmatch(value)) is None:
        raise SpeechRuntimeOutputError("speech timestamp is malformed")
    hours, minutes, seconds, milliseconds = (int(part) for part in match.groups())
    if minutes >= 60 or seconds >= 60:
        raise SpeechRuntimeOutputError("speech timestamp is malformed")
    return Decimal(hours * 3600 + minutes * 60 + seconds) + Decimal(milliseconds) / 1000
