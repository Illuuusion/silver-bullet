"""Multilingual Studio producer, separate from the pinned legacy English producer."""

import json
import shutil
from dataclasses import replace
from decimal import Decimal
from hashlib import file_digest
from pathlib import Path

from app.content.speech_transcription import SpeechTranscriptResult
from app.infrastructure.whisper_cpp import (
    SpeechRuntimeConfigurationError,
    SpeechRuntimeOutputError,
    inspect_inference_audio_duration,
    parse_whisper_json,
    run_bounded_process,
    validate_speech_timing,
)

MODEL_ID = "whisper.cpp-small"
MODEL_SHA256 = "1be3a9b2063867b937e64e2ec7483364a79917e157fa98c5d94b5c1fffea987b"
CONFIG_VERSION = "studio-v1-auto-sns-cpu2"


class StudioSpeech:
    def __init__(self, executable: str, model: Path, timeout: float = 300) -> None:
        resolved = shutil.which(executable)
        if resolved is None or not model.is_file():
            raise SpeechRuntimeConfigurationError("multilingual speech runtime unavailable")
        with model.open("rb") as artifact:
            if file_digest(artifact, "sha256").hexdigest() != MODEL_SHA256:
                raise SpeechRuntimeConfigurationError("multilingual speech model checksum differs")
        self.executable, self.model, self.timeout = resolved, model, timeout
        with Path(resolved).open("rb") as runtime:
            self.executable_sha256 = file_digest(runtime, "sha256").hexdigest()

    async def transcribe(self, audio_path: Path, output_prefix: Path) -> SpeechTranscriptResult:
        duration = inspect_inference_audio_duration(audio_path)
        code, _, _ = await run_bounded_process(
            self.executable,
            "-ng",
            "-sns",
            "-t",
            "2",
            "-p",
            "1",
            "-l",
            "auto",
            "-m",
            str(self.model),
            "-f",
            str(audio_path),
            "-oj",
            "-of",
            str(output_prefix),
            timeout=self.timeout,
        )
        if code:
            raise SpeechRuntimeOutputError("multilingual speech process failed")
        output = output_prefix.with_suffix(".json")
        try:
            if output.stat().st_size > 1_000_000:
                raise SpeechRuntimeOutputError("speech JSON exceeds safe limit")
            payload = json.loads(output.read_text(encoding="utf-8"))
            return parse_studio_speech(payload, duration)
        except (OSError, UnicodeError, ValueError) as error:
            raise SpeechRuntimeOutputError("speech JSON missing or malformed") from error


def parse_studio_speech(payload: object, duration: Decimal) -> SpeechTranscriptResult:
    # Keep the legacy parser/timing contract; never clamp a prediction to fit audio.
    result = parse_whisper_json(payload, multilingual=True)
    # The shared exception diagnostics identify the legacy model. Studio records its
    # own producer and only the exception type, never those legacy diagnostics.
    validate_speech_timing(result, duration)
    return replace(result, input_duration_seconds=duration)
