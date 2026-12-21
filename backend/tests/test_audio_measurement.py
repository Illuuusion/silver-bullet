import asyncio
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from app.content.media_measurements import VideoMeasurementCorruptMediaError
from app.infrastructure.audio_probe import (
    FfmpegAudioAnalyzer,
    first_audio_parameters,
    parse_audio_output,
)
from app.infrastructure.video_probe import FfprobeVideoProbe, run_video_tool


async def _fixture(path: Path, audio_filter: str | None, *, stereo: bool = False) -> None:
    args = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=64x64:r=10:d=4",
    ]
    if audio_filter is not None:
        args.extend(["-f", "lavfi", "-i", audio_filter])
        if stereo:
            args.extend(["-ac", "2"])
    args.extend(["-c:v", "mpeg4", "-t", "4"])
    if audio_filter is not None:
        args.extend(["-c:a", "pcm_s16le"])
    args.append(str(path))
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    _, stderr = await process.communicate()
    assert process.returncode == 0, stderr.decode()


@pytest.mark.asyncio
async def test_real_audio_fixtures(tmp_path: Path) -> None:
    analyzer = FfmpegAudioAnalyzer()
    no_audio = tmp_path / "no_audio.mkv"
    silent = tmp_path / "silent.mkv"
    active = tmp_path / "active.mkv"
    mixed = tmp_path / "mixed.mkv"
    quieter = tmp_path / "quieter.mkv"
    stereo = tmp_path / "stereo.mkv"
    await _fixture(no_audio, None)
    await _fixture(silent, "anullsrc=r=48000:cl=mono:d=4")
    await _fixture(active, "sine=frequency=1000:sample_rate=48000:duration=4")
    await _fixture(
        mixed,
        r"aevalsrc=if(between(t\,1\,3)\,0.5*sin(2*PI*1000*t)\,0):s=48000:d=4",
    )
    await _fixture(quieter, "sine=frequency=1000:sample_rate=48000:duration=4,volume=0.25")
    await _fixture(stereo, "sine=frequency=1000:sample_rate=48000:duration=4", stereo=True)

    unavailable = await analyzer.analyze(no_audio, asset_id=uuid4())
    assert unavailable.audio_duration_seconds is None
    assert unavailable.silence_fraction is None
    silence = await analyzer.analyze(silent, asset_id=uuid4())
    tone = await analyzer.analyze(active, asset_id=uuid4())
    partly = await analyzer.analyze(mixed, asset_id=uuid4())
    quiet = await analyzer.analyze(quieter, asset_id=uuid4())
    two_channels = await analyzer.analyze(stereo, asset_id=uuid4())
    assert silence.silence_fraction == "1"
    assert silence.active_audio_fraction == "0"
    assert silence.rms_dbfs is None and silence.peak_dbfs is None
    assert tone.silence_fraction == "0" and tone.active_audio_fraction == "1"
    assert abs(Decimal(partly.silence_fraction or "0") - Decimal("0.5")) < Decimal("0.02")
    assert abs(Decimal(partly.active_audio_fraction or "0") - Decimal("0.5")) < Decimal("0.02")
    assert Decimal(tone.rms_dbfs or "-100") > Decimal(quiet.rms_dbfs or "-100")
    assert Decimal(tone.peak_dbfs or "-100") > Decimal(quiet.peak_dbfs or "-100")
    assert two_channels.silence_fraction == "0"
    assert two_channels.rms_dbfs is not None
    assert two_channels.audio_duration_seconds == "4"


@pytest.mark.asyncio
async def test_offset_audio_uses_decoded_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "offset.mkv"
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=64x64:r=10:d=4",
        "-itsoffset",
        "2",
        "-f",
        "lavfi",
        "-i",
        r"aevalsrc=if(lt(t\,1)\,0\,0.5*sin(2*PI*1000*t)):s=48000:d=2",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "mpeg4",
        "-c:a",
        "pcm_s16le",
        "-t",
        "4",
        str(path),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await process.communicate()
    assert process.returncode == 0, stderr.decode()
    payload = await FfprobeVideoProbe().inspect_payload(path)
    assert first_audio_parameters(payload) == (48000, 1)
    analyzed_stderr: list[str] = []

    async def record_output(executable: str, *args: str, timeout_seconds: float) -> tuple[str, str]:
        output = await run_video_tool(executable, *args, timeout_seconds=timeout_seconds)
        analyzed_stderr.append(output[1])
        return output

    monkeypatch.setattr("app.infrastructure.audio_probe.run_video_tool", record_output)
    measurement = await FfmpegAudioAnalyzer().analyze(path, asset_id=uuid4())
    assert "n_samples: 96000" in analyzed_stderr[0]
    assert measurement.audio_duration_seconds == "2"
    assert abs(Decimal(measurement.silence_fraction or "0") - Decimal("0.5")) < Decimal("0.02")
    assert abs(Decimal(measurement.active_audio_fraction or "0") - Decimal("0.5")) < Decimal("0.02")


def _stderr(*events: str, samples: str = "48000") -> str:
    lines = [f"[Parsed_silencedetect_1 @ 0x123] {event}" for event in events]
    lines.extend(
        [
            f"[Parsed_volumedetect_2 @ 0x456] n_samples: {samples}",
            "[Parsed_volumedetect_2 @ 0x456] mean_volume: -21.1 dB",
            "[Parsed_volumedetect_2 @ 0x456] max_volume: -18.1 dB",
        ]
    )
    return "\n".join(lines)


def _parse(*events: str, samples: str = "48000", sample_rate: int = 48000, channel_count: int = 1):
    return parse_audio_output(
        "out_time_us=4000000\nprogress=end",
        _stderr(*events, samples=samples),
        asset_id=uuid4(),
        sample_rate=sample_rate,
        channel_count=channel_count,
    )


def test_audio_parser_accepts_ordered_intervals_and_no_silence() -> None:
    assert _parse().silence_fraction == "0"
    assert (
        _parse("silence_start: 0", "silence_end: 1 | silence_duration: 1").silence_fraction == "1"
    )
    multiple = _parse(
        "silence_start: 0",
        "silence_end: 0.25 | silence_duration: 0.25",
        "silence_start: 0.5",
        "silence_end: 0.75 | silence_duration: 0.25",
    )
    assert multiple.silence_fraction == "0.50"


def test_ffmpeg_715_silencedetect_logger_prefix() -> None:
    stderr = _stderr("silence_start: 0", "silence_end: 1 | silence_duration: 1")
    stderr = stderr.replace("[Parsed_silencedetect_1 @ 0x123]", "[silencedetect @ 0x123]")
    measured = parse_audio_output(
        "progress=end",
        stderr,
        asset_id=uuid4(),
        sample_rate=48000,
        channel_count=1,
    )
    assert measured.silence_fraction == "1"
    with pytest.raises(VideoMeasurementCorruptMediaError):
        parse_audio_output(
            "progress=end",
            stderr.replace("silence_end: 1", "silence_end: broken"),
            asset_id=uuid4(),
            sample_rate=48000,
            channel_count=1,
        )
    with pytest.raises(VideoMeasurementCorruptMediaError):
        parse_audio_output(
            "progress=end",
            stderr.replace("[silencedetect @ 0x123]", "[unrelated @ 0x123]"),
            asset_id=uuid4(),
            sample_rate=48000,
            channel_count=1,
        )


@pytest.mark.parametrize(
    "events",
    [
        ("silence_start: nonsense",),
        ("silence_start: 0", "silence_end: nonsense"),
        ("silence_end: 0.5",),
        ("silence_start: 0", "silence_start: 0.2", "silence_end: 0.5"),
        ("silence_start: 0.2", "silence_end: 0.1"),
        ("silence_start: 0", "silence_end: 1.001"),
        ("silence_start: 0",),
    ],
)
def test_audio_parser_rejects_malformed_silence(events: tuple[str, ...]) -> None:
    with pytest.raises(VideoMeasurementCorruptMediaError):
        _parse(*events)


def test_audio_parser_rejects_invalid_completion_summary_or_rate() -> None:
    with pytest.raises(VideoMeasurementCorruptMediaError):
        parse_audio_output(
            "out_time_us=1000000\nprogress=end",
            "",
            asset_id=uuid4(),
            sample_rate=48000,
            channel_count=1,
        )
    with pytest.raises(VideoMeasurementCorruptMediaError):
        parse_audio_output(
            "out_time_us=1000000", _stderr(), asset_id=uuid4(), sample_rate=48000, channel_count=1
        )
    with pytest.raises(VideoMeasurementCorruptMediaError):
        _parse(samples="bad")
    with pytest.raises(VideoMeasurementCorruptMediaError):
        parse_audio_output(
            "progress=end",
            _stderr() + "\n[Parsed_volumedetect_2 @ 0x456] n_samples: bad",
            asset_id=uuid4(),
            sample_rate=48000,
            channel_count=1,
        )
    with pytest.raises(VideoMeasurementCorruptMediaError):
        _parse(sample_rate=0)
    with pytest.raises(VideoMeasurementCorruptMediaError):
        _parse(channel_count=0)
    with pytest.raises(VideoMeasurementCorruptMediaError):
        first_audio_parameters(
            {"streams": [{"codec_type": "audio", "sample_rate": "0", "channels": 1}]}
        )


def test_audio_duration_bound_is_exact() -> None:
    assert _parse(samples="8640000").audio_duration_seconds == "180"
    with pytest.raises(VideoMeasurementCorruptMediaError):
        _parse(samples="8640048")
