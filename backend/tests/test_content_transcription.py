import asyncio
from decimal import Decimal
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest

from app.content.media_measurements import MaterializedStoredObject, StoredMediaAssetMetadata
from app.content.speech_transcription import (
    AudioInspection,
    SpeechTranscriptResult,
    TranscribeStoredMedia,
)
from app.content.transcripts import RegisterGeneratedTranscript
from app.infrastructure.whisper_cpp import (
    SpeechRuntimeConfigurationError,
    SpeechRuntimeOutputError,
    WhisperCppTranscriber,
    parse_whisper_json,
    run_bounded_process,
)


class NoOutputTranscriber(WhisperCppTranscriber):
    def __init__(self, model_path: Path) -> None:
        self._executable = "/usr/bin/true"
        self._model_path = model_path
        self._timeout = 1


def test_missing_required_output_is_not_silence() -> None:
    with pytest.raises(SpeechRuntimeOutputError):
        parse_whisper_json({"transcription": []})


def test_valid_empty_output_is_silence() -> None:
    result = parse_whisper_json(
        {
            "params": {"language": "en", "translate": False},
            "result": {"language": "en"},
            "transcription": [],
        }
    )
    assert result.full_text == ""
    assert result.language is None
    assert result.segments == ()


def test_missing_model_is_explicit_configuration_failure(tmp_path: Path) -> None:
    with pytest.raises(SpeechRuntimeConfigurationError):
        WhisperCppTranscriber("whisper-cli", tmp_path / "missing-model.bin")


@pytest.mark.asyncio
async def test_zero_exit_without_json_is_not_silence(tmp_path: Path) -> None:
    transcriber = NoOutputTranscriber(tmp_path / "unused-model.bin")
    with pytest.raises(SpeechRuntimeOutputError):
        await transcriber.transcribe(tmp_path / "audio.wav", tmp_path / "output")


@pytest.mark.asyncio
async def test_subprocess_timeout_reaps_child(monkeypatch: pytest.MonkeyPatch) -> None:
    processes: list[asyncio.subprocess.Process] = []
    original = asyncio.create_subprocess_exec

    async def capture(
        program: str,
        *args: str,
        stdout: int | None = None,
        stderr: int | None = None,
        env: dict[str, str] | None = None,
    ) -> asyncio.subprocess.Process:
        process = await original(program, *args, stdout=stdout, stderr=stderr, env=env)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    with pytest.raises(TimeoutError):
        await run_bounded_process("sleep", "5", timeout=0.01)
    assert len(processes) == 1 and processes[0].returncode is not None


@pytest.mark.asyncio
async def test_subprocess_cancellation_reaps_child(monkeypatch: pytest.MonkeyPatch) -> None:
    processes: list[asyncio.subprocess.Process] = []
    original = asyncio.create_subprocess_exec

    async def capture(
        program: str,
        *args: str,
        stdout: int | None = None,
        stderr: int | None = None,
        env: dict[str, str] | None = None,
    ) -> asyncio.subprocess.Process:
        process = await original(program, *args, stdout=stdout, stderr=stderr, env=env)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    task = asyncio.create_task(run_bounded_process("sleep", "5", timeout=10))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(processes) == 1 and processes[0].returncode is not None


@pytest.mark.asyncio
async def test_cancellation_removes_materialized_and_extracted_files() -> None:
    asset_id = uuid4()
    entered_inference = asyncio.Event()
    materialized_directory: Path | None = None

    class Inspector:
        async def inspect(self, asset_id: UUID) -> StoredMediaAssetMetadata | None:
            return StoredMediaAssetMetadata(
                asset_id=asset_id,
                content_item_id=uuid4(),
                acquisition_state="stored",
                media_kind="video",
                storage_key="test-object",
                content_type="video/mp4",
                byte_size=1,
                sha256="test-sha",
                duration_seconds="1",
            )

    class Reader:
        async def get_generated(
            self, asset_id: UUID, stt_version: int, model_id: str, config_version: str
        ) -> None:
            return None

    class Materializer:
        async def download_to_file(
            self, storage_key: str, destination: Path, *, max_bytes: int
        ) -> MaterializedStoredObject:
            nonlocal materialized_directory
            materialized_directory = destination.parent
            destination.write_bytes(b"x")
            return MaterializedStoredObject(byte_size=1, sha256="test-sha")

    class AudioProbe:
        async def inspect(self, path: Path, asset_id: UUID) -> AudioInspection:
            return AudioInspection(has_audio=True, duration_seconds=Decimal(1))

    class Extractor:
        async def extract(self, source: Path, destination: Path) -> None:
            destination.write_bytes(b"audio")

    class WaitingTranscriber:
        async def transcribe(self, audio_path: Path, output_prefix: Path) -> SpeechTranscriptResult:
            entered_inference.set()
            await asyncio.Event().wait()
            raise AssertionError("inference must be cancelled")

    service = TranscribeStoredMedia(
        Inspector(),
        Reader(),
        Materializer(),
        AudioProbe(),
        Extractor(),
        WaitingTranscriber(),
        cast(RegisterGeneratedTranscript, object()),
        max_bytes=10,
    )
    task = asyncio.create_task(service.execute(asset_id))
    await asyncio.wait_for(entered_inference.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert materialized_directory is not None and not materialized_directory.exists()
