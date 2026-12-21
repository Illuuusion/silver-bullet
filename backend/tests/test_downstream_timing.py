"""Regressions for real timing contracts without creator content."""

from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from app.content.models import ContentTranscriptSegment, ContentVideoAnalysis
from app.content.representation import RepresentationProvenanceError, build_evidence
from app.content.speech_transcription import SpeechSegment, SpeechTranscriptResult
from app.infrastructure.visual_ocr import FfprobeFrameSamplingProbe
from app.infrastructure.whisper_cpp import SpeechRuntimeOutputError, validate_speech_timing


@pytest.mark.parametrize("end", ["10", "10.001", "11.804717"])
def test_sample_duration_is_an_exact_bound_and_raw_timing_is_preserved(end: str) -> None:
    segment = SpeechSegment(start_seconds=Decimal(0), end_seconds=Decimal(end), text="fixture")
    result = SpeechTranscriptResult(language="en", full_text="fixture", segments=(segment,))
    if end == "10":
        validate_speech_timing(result, Decimal(10))
    else:
        with pytest.raises(SpeechRuntimeOutputError):
            validate_speech_timing(result, Decimal(10))
    assert result.segments[0] is segment and segment.end_seconds == Decimal(end)


@pytest.mark.parametrize("times", [("-1", "1"), ("2", "1"), ("NaN", "1"), ("0", "Infinity")])
def test_malformed_speech_timing_rejected(times: tuple[str, str]) -> None:
    result = SpeechTranscriptResult(
        language="en",
        full_text="fixture",
        segments=(
            SpeechSegment(
                start_seconds=Decimal(times[0]), end_seconds=Decimal(times[1]), text="fixture"
            ),
        ),
    )
    with pytest.raises(SpeechRuntimeOutputError):
        validate_speech_timing(result, Decimal(10))


def test_assembler_rejects_nonmonotonic_segments() -> None:
    video = ContentVideoAnalysis(
        id=uuid4(),
        status="observed",
        duration_seconds=Decimal(10),
        measurement_version=3,
        cut_count=0,
    )
    segments = tuple(
        ContentTranscriptSegment(
            id=uuid4(),
            ordinal=i,
            start_seconds=Decimal(start),
            end_seconds=Decimal(end),
            text="fixture",
        )
        for i, (start, end) in enumerate([(0, 5), (4, 6)])
    )
    with pytest.raises(RepresentationProvenanceError):
        build_evidence(video, (), None, segments, None, None, ())


@pytest.mark.asyncio
@pytest.mark.parametrize("last", ["21.333333", "0.000000", "8.000000"])
async def test_ocr_samples_never_seek_after_last_decoded_frame(
    monkeypatch: pytest.MonkeyPatch,
    last: str,
) -> None:
    async def probe(*_args: object, **_kwargs: object) -> tuple[str, str]:
        return (
            '{"frames":[{"best_effort_timestamp_time":"0.000000"},{"best_effort_timestamp_time":"'
            + last
            + '"}]}',
            "",
        )

    monkeypatch.setattr("app.infrastructure.visual_ocr.run_video_tool", probe)
    timestamps = await FfprobeFrameSamplingProbe().timestamps(Path("fixture"), Decimal("21.498821"))
    assert timestamps and max(timestamps) <= Decimal(last)
    assert len(set(timestamps)) == len(timestamps)


@pytest.mark.asyncio
async def test_no_decoded_frames_is_invalid_media(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.content.media_measurements import VideoMeasurementCorruptMediaError

    async def probe(*_args: object, **_kwargs: object) -> tuple[str, str]:
        return '{"frames":[]}', ""

    monkeypatch.setattr("app.infrastructure.visual_ocr.run_video_tool", probe)
    with pytest.raises(VideoMeasurementCorruptMediaError):
        await FfprobeFrameSamplingProbe().timestamps(Path("fixture"), Decimal(10))


@pytest.mark.parametrize(
    "completed,expected", [(3, "partially_analyzed"), (4, "ready_for_results")]
)
def test_decision_does_not_override_incomplete_analysis(completed: int, expected: str) -> None:
    from app.creators.workspace import (
        WorkspaceAnalysis,
        WorkspaceImport,
        WorkspaceResults,
        workspace_state,
    )
    from app.social.application.browser_connections import BrowserConnectionStatus

    state, action = workspace_state(
        BrowserConnectionStatus(provider="instagram", state="connected"),
        WorkspaceImport(state="completed"),
        WorkspaceAnalysis(total_imported=4, completed_count=completed, failed_count=4 - completed),
        WorkspaceResults(decision_available=True),
    )
    assert state == expected
    assert action == "view_results"


@pytest.mark.asyncio
async def test_whisper_producer_rejects_pilot_overrun_from_actual_wav_samples(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import wave

    from test_content_transcription import NoOutputTranscriber

    audio = tmp_path / "input.wav"
    with wave.open(str(audio), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\0\0" * 157130)
    prefix = tmp_path / "output"
    prefix.with_suffix(".json").write_text(
        json.dumps(
            {
                "params": {"language": "en", "translate": False},
                "result": {"language": "en"},
                "transcription": [
                    {
                        "timestamps": {"from": "00:00:08,960", "to": "00:00:11,740"},
                        "offsets": {"from": 8960, "to": 11740},
                        "text": "fixture",
                    }
                ],
            }
        )
    )

    async def process(*_args: object, **_kwargs: object) -> tuple[int, bytes, bytes]:
        return 0, b"", b""

    monkeypatch.setattr("app.infrastructure.whisper_cpp.run_bounded_process", process)
    with pytest.raises(SpeechRuntimeOutputError, match="input samples"):
        await NoOutputTranscriber(tmp_path / "unused").transcribe(audio, prefix)


@pytest.mark.asyncio
async def test_real_ffmpeg_container_audio_tail_does_not_break_v2_ocr(tmp_path: Path) -> None:
    import shutil
    import subprocess

    from app.infrastructure.video_probe import FfprobeVideoProbe
    from app.infrastructure.visual_ocr import FfmpegPngFrameExtractor

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools are required")
    source = tmp_path / "fixture.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=size=32x32:rate=10:duration=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono",
            "-t",
            "1.3",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    technical = await FfprobeVideoProbe().inspect(source, asset_id=uuid4())
    assert technical.duration_seconds is not None
    duration = Decimal(technical.duration_seconds)
    from app.content.visual_ocr import VisualOcrOutputError

    # This clip is shorter than the legacy end-inset gap, so request its known tail directly.
    with pytest.raises(VisualOcrOutputError, match="sampled frame"):
        await FfmpegPngFrameExtractor().extract(
            source, duration - Decimal("0.1"), tmp_path / "tail.png"
        )
    timestamps = await FfprobeFrameSamplingProbe().timestamps(source, duration)
    assert max(timestamps) <= Decimal("0.9")
    for index, timestamp in enumerate(timestamps):
        await FfmpegPngFrameExtractor().extract(source, timestamp, tmp_path / f"v2-{index}.png")
