"""The real-shaped EOF prediction must fail without manufacturing canonical timing."""

import json
import wave
from decimal import Decimal
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest

from app.content.speech_transcription import SpeechSegment, SpeechTranscriptResult
from app.content.transcripts import (
    ContentTranscriptValidationError,
    GeneratedTranscriptInput,
    GeneratedTranscriptUnitOfWork,
    RegisterGeneratedTranscript,
    TranscriptSegmentV1,
)
from app.infrastructure.whisper_cpp import (
    SpeechRuntimeOutputError,
    SpeechTimingContractError,
    inspect_inference_audio_duration,
    parse_whisper_json,
    validate_speech_timing,
)
from test_content_transcription import NoOutputTranscriber


def audio_file(
    path: Path, *, frames: int = 157130, channels: int = 1, width: int = 2, rate: int = 16000
) -> None:
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(channels)
        audio.setsampwidth(width)
        audio.setframerate(rate)
        audio.writeframes(b"\0" * frames * channels * width)


def raw_output() -> dict[str, object]:
    endpoints = (0, 2480, 5760, 8960, 11740)
    return {
        "params": {"language": "en", "translate": False},
        "result": {"language": "en"},
        "transcription": [
            {
                "timestamps": {
                    "from": f"00:00:{start // 1000:02},{start % 1000:03}",
                    "to": f"00:00:{end // 1000:02},{end % 1000:03}",
                },
                "offsets": {"from": start, "to": end},
                "text": "fixture",
            }
            for start, end in zip(endpoints[:-1], endpoints[1:], strict=True)
        ],
    }


def test_real_shaped_raw_output_conversion_and_failure_provenance() -> None:
    payload = raw_output()
    result = parse_whisper_json(payload)
    assert tuple((s.start_seconds, s.end_seconds) for s in result.segments) == tuple(
        (Decimal(start), Decimal(end))
        for start, end in (
            ("0", "2.480"),
            ("2.480", "5.760"),
            ("5.760", "8.960"),
            ("8.960", "11.740"),
        )
    )
    with pytest.raises(SpeechTimingContractError) as failure:
        validate_speech_timing(result, Decimal("9.820625"))
    assert failure.value.ordinal == 3
    assert failure.value.raw_start_seconds == Decimal("8.960")
    assert failure.value.raw_end_seconds == Decimal("11.740")
    assert failure.value.input_duration_seconds == Decimal("9.820625")
    assert "fixture" not in str(failure.value)
    assert payload == raw_output()
    assert result.segments[-1].end_seconds == Decimal("11.740")
    diagnostics = failure.value.safe_diagnostics()
    assert Decimal(str(diagnostics["raw_end_seconds"])) == Decimal("11.740")
    assert diagnostics["input_duration_seconds"] == "9.820625"
    assert diagnostics["model_id"] == "whisper.cpp-tiny.en"
    assert diagnostics["stt_version"] == 1
    assert "fixture" not in json.dumps(diagnostics)


@pytest.mark.parametrize("duration", ["0", "-1", "NaN", "Infinity", "-Infinity"])
@pytest.mark.parametrize("has_segments", [False, True])
def test_invalid_input_duration_is_not_silence(duration: str, has_segments: bool) -> None:
    result = SpeechTranscriptResult(
        language=None,
        full_text="",
        segments=(SpeechSegment(start_seconds=Decimal(0), end_seconds=Decimal(1), text="fixture"),)
        if has_segments
        else (),
    )
    with pytest.raises(SpeechRuntimeOutputError):
        validate_speech_timing(result, Decimal(duration))


@pytest.mark.parametrize("times", [((0, 1), (Decimal("0.999"), 2)), ((0, 0),), ((1, 1),)])
def test_overlap_and_collapsed_text_segments_fail(times: tuple[tuple[object, object], ...]) -> None:
    result = SpeechTranscriptResult(
        language="en",
        full_text="fixture",
        segments=tuple(
            SpeechSegment(
                start_seconds=Decimal(str(start)), end_seconds=Decimal(str(end)), text="fixture"
            )
            for start, end in times
        ),
    )
    with pytest.raises(SpeechTimingContractError):
        validate_speech_timing(result, Decimal(10))


def test_exact_sample_endpoint_accepted_without_rounding(tmp_path: Path) -> None:
    audio = tmp_path / "audio.wav"
    audio_file(audio)
    duration = inspect_inference_audio_duration(audio)
    assert duration == Decimal("9.820625")
    result = SpeechTranscriptResult(
        language="en",
        full_text="fixture",
        segments=(
            SpeechSegment(start_seconds=Decimal("8.960"), end_seconds=duration, text="fixture"),
        ),
    )
    validate_speech_timing(result, duration)
    assert result.segments[0].end_seconds == duration


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["stereo", "8bit", "rate", "empty", "truncated"])
async def test_invalid_inference_pcm_rejected_before_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    audio = tmp_path / "audio.wav"
    audio_file(
        audio,
        frames=0 if mode == "empty" else 157130,
        channels=2 if mode == "stereo" else 1,
        width=1 if mode == "8bit" else 2,
        rate=8000 if mode == "rate" else 16000,
    )
    if mode == "truncated":
        audio.write_bytes(audio.read_bytes()[:-32000])

    async def unexpected_process(*_args: object, **_kwargs: object) -> tuple[int, bytes, bytes]:
        raise AssertionError("invalid PCM must not reach inference")

    monkeypatch.setattr("app.infrastructure.whisper_cpp.run_bounded_process", unexpected_process)
    with pytest.raises(SpeechRuntimeOutputError):
        await NoOutputTranscriber(tmp_path / "unused").transcribe(audio, tmp_path / "output")


@pytest.mark.asyncio
async def test_real_shaped_producer_failure_never_returns_canonical_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audio = tmp_path / "audio.wav"
    audio_file(audio)
    prefix = tmp_path / "output"

    async def process(*args: str, **_kwargs: object) -> tuple[int, bytes, bytes]:
        assert args[args.index("-f") + 1] == str(audio)
        prefix.with_suffix(".json").write_text(json.dumps(raw_output()))
        return 0, b"", b""

    monkeypatch.setattr("app.infrastructure.whisper_cpp.run_bounded_process", process)
    with pytest.raises(SpeechTimingContractError):
        await NoOutputTranscriber(tmp_path / "unused").transcribe(audio, prefix)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "duration,end",
    [("9.820625", "11.740"), ("0", "0"), ("-1", "0"), ("NaN", "1"), ("Infinity", "1"), ("1", "0")],
)
async def test_registration_rejects_invalid_bounded_output_before_transaction(
    duration: str,
    end: str,
) -> None:
    # object has no UoW interface: reaching persistence would fail the regression.
    registrar = RegisterGeneratedTranscript(cast(GeneratedTranscriptUnitOfWork, object()))
    with pytest.raises(ContentTranscriptValidationError):
        await registrar.execute(
            GeneratedTranscriptInput(
                input_duration_seconds=Decimal(duration),
                asset_id=uuid4(),
                stt_version=1,
                model_id="fixture",
                config_version="fixture",
                language="en",
                text="fixture",
                segments=(
                    TranscriptSegmentV1(
                        ordinal=0,
                        start_seconds=Decimal(0),
                        end_seconds=Decimal(end),
                        text="fixture",
                    ),
                ),
            )
        )


@pytest.mark.asyncio
async def test_valid_producer_preserves_bound_at_canonical_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audio = tmp_path / "audio.wav"
    audio_file(audio, frames=187840)  # exactly 11.740 s, matching the raw fixture endpoint
    prefix = tmp_path / "output"

    async def process(*_args: object, **_kwargs: object) -> tuple[int, bytes, bytes]:
        prefix.with_suffix(".json").write_text(json.dumps(raw_output()))
        return 0, b"", b""

    monkeypatch.setattr("app.infrastructure.whisper_cpp.run_bounded_process", process)
    result = await NoOutputTranscriber(tmp_path / "unused").transcribe(audio, prefix)
    assert result.input_duration_seconds == Decimal("11.740")
    assert result.segments == parse_whisper_json(raw_output()).segments


@pytest.mark.asyncio
async def test_invalid_real_shaped_inference_cannot_reach_registrar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from app.content.media_measurements import MaterializedStoredObject, StoredMediaAssetMetadata
    from app.content.speech_transcription import AudioInspection, TranscribeStoredMedia

    asset_id = uuid4()
    inspector = AsyncMock()
    inspector.inspect.return_value = StoredMediaAssetMetadata(
        asset_id=asset_id,
        content_item_id=uuid4(),
        acquisition_state="stored",
        media_kind="video",
        storage_key="fixture",
        content_type="video/mp4",
        byte_size=1,
        sha256="fixture",
        duration_seconds="9.935283",
    )
    reader = AsyncMock()
    reader.get_generated.return_value = None
    materializer = AsyncMock()
    materializer.download_to_file.return_value = MaterializedStoredObject(
        byte_size=1,
        sha256="fixture",
    )
    audio_inspector = AsyncMock()
    audio_inspector.inspect.return_value = AudioInspection(
        has_audio=True,
        duration_seconds=Decimal("9.935283"),
    )
    extractor = AsyncMock()

    def extract(_source: Path, destination: Path) -> None:
        audio_file(destination)

    extractor.extract.side_effect = extract
    registrar = AsyncMock(spec=RegisterGeneratedTranscript)

    async def process(*args: str, **_kwargs: object) -> tuple[int, bytes, bytes]:
        prefix = Path(args[args.index("-of") + 1])
        prefix.with_suffix(".json").write_text(json.dumps(raw_output()))
        return 0, b"", b""

    monkeypatch.setattr("app.infrastructure.whisper_cpp.run_bounded_process", process)
    service = TranscribeStoredMedia(
        inspector,
        reader,
        materializer,
        audio_inspector,
        extractor,
        NoOutputTranscriber(tmp_path / "unused"),
        registrar,
        max_bytes=100,
    )
    with pytest.raises(SpeechTimingContractError):
        await service.execute(asset_id)
    registrar.execute.assert_not_awaited()
