import asyncio
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from app.content.media_measurements import (
    VideoMeasurementCorruptMediaError,
    VideoMeasurementTransientError,
)
from app.infrastructure.video_probe import (
    FfmpegVideoCutDetector,
    LogicalLines,
    calculate_cuts_per_minute,
    run_cut_detector,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("colors", "expected_cut_count"),
    [
        (("black",), 0),
        (("black", "white"), 1),
        (("black", "white", "red"), 2),
        (("black", "white", "black"), 2),
    ],
    ids=("zero-cut", "one-hard-cut", "two-hard-cuts", "return-to-first"),
)
async def test_real_ffmpeg_detects_hard_cut_boundaries(
    tmp_path: Path, colors: tuple[str, ...], expected_cut_count: int
) -> None:
    video = tmp_path / f"{expected_cut_count}-cuts.mp4"
    await _make_color_segments(video, colors)

    measurement = await FfmpegVideoCutDetector().detect(
        video,
        asset_id=uuid4(),
        duration_seconds=str(len(colors)),
        has_video_stream=True,
    )

    assert measurement.cut_count == expected_cut_count
    timestamps = tuple(Decimal(value) for value in measurement.cut_timestamps_seconds)
    assert len(timestamps) == expected_cut_count
    assert timestamps == tuple(Decimal(index) for index in range(1, len(colors)))


@pytest.mark.asyncio
async def test_real_ffmpeg_continuous_motion_has_no_hard_cut(tmp_path: Path) -> None:
    video = tmp_path / "continuous-motion.mp4"
    await _run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=160x120:r=25:d=2",
        "-c:v",
        "mpeg4",
        str(video),
    )

    measurement = await FfmpegVideoCutDetector().detect(
        video,
        asset_id=uuid4(),
        duration_seconds="2",
        has_video_stream=True,
    )

    assert measurement.cut_count == 0
    assert measurement.cut_timestamps_seconds == ()


@pytest.mark.asyncio
async def test_real_ffmpeg_counts_high_cut_density_with_bounded_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "high-cut-density.mp4"
    pattern = tmp_path / "four-frame-pattern.mp4"
    await _run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=160x120:r=30:d=0.066667",
        "-f",
        "lavfi",
        "-i",
        "color=c=white:s=160x120:r=30:d=0.066667",
        "-filter_complex",
        "[0:v][1:v]concat=n=2:v=1:a=0[v]",
        "-map",
        "[v]",
        "-c:v",
        "mpeg4",
        str(pattern),
    )
    await _run_ffmpeg("-stream_loop", "3749", "-i", str(pattern), "-c", "copy", str(video))
    monkeypatch.setattr("app.infrastructure.video_probe._CUT_DIAGNOSTIC_BYTES", 1024)

    result = await run_cut_detector(
        "-v",
        "info",
        "-nostats",
        "-progress",
        "pipe:1",
        "-i",
        str(video),
        "-an",
        "-vf",
        "select='gt(scene,0.30)',showinfo",
        "-f",
        "null",
        "-",
        timeout_seconds=45,
    )
    measurement = await FfmpegVideoCutDetector().detect(
        video, asset_id=uuid4(), duration_seconds="500", has_video_stream=True
    )

    assert result.cut_count == measurement.cut_count == 7499
    assert result.stderr_bytes > 1_000_000
    assert len(result.diagnostics) <= 1024
    assert result.cut_timestamps_seconds == measurement.cut_timestamps_seconds
    assert len(result.cut_timestamps_seconds) == 7499
    assert all(
        Decimal(left) < Decimal(right)
        for left, right in zip(
            result.cut_timestamps_seconds, result.cut_timestamps_seconds[1:], strict=False
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stderr_chunks", "progress_chunks"),
    [
        ([], [b"frame=1\nprogress=end\n"]),
        ([b"[Parsed_showinfo_1] n: 0\n"], [b"frame=2\nprogress=end\n"]),
        ([b"[Parsed_showinfo_1] n: 0\n"], [b"frame=1\nprogress=continue\n"]),
        ([], [b"frame=0\nprogress=continue\nprogress=end\n"]),
        ([], [b"progress=end\n"]),
        ([], [b"frame=abc\nprogress=end\n"]),
        ([], [b"frame=0\nprogress=end\nframe=1\n"]),
        ([], [b"frame=0\nprogress=end\nprogress=continue\n"]),
        ([], [b"frame=0\nframe=1\nprogress=end\n"]),
    ],
    ids=(
        "missing-showinfo",
        "count-mismatch",
        "missing-completion",
        "stale-frame-from-previous-snapshot",
        "missing-terminal-frame",
        "malformed-terminal-frame",
        "frame-after-end",
        "progress-after-end",
        "conflicting-frame-fields",
    ),
)
async def test_malformed_detector_output_is_permanent(
    monkeypatch: pytest.MonkeyPatch,
    stderr_chunks: list[bytes],
    progress_chunks: list[bytes],
) -> None:
    process = _CompletedProcess(stderr_chunks, progress_chunks)
    monkeypatch.setattr(
        "app.infrastructure.video_probe.asyncio.create_subprocess_exec",
        _process_factory(process),
    )
    with pytest.raises(VideoMeasurementCorruptMediaError, match="malformed cut-detector output"):
        await run_cut_detector(timeout_seconds=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "progress_output",
    (
        b"frame=1\nprogress=continue\nframe=2\nprogress=end\n",
        b"frame=2\nframe=2\nprogress=end\n",
    ),
    ids=("final-snapshot-wins", "identical-duplicate-frame"),
)
async def test_terminal_snapshot_frame_is_authoritative(
    monkeypatch: pytest.MonkeyPatch, progress_output: bytes
) -> None:
    process = _CompletedProcess(
        [b"[Parsed_showinfo_1] n: 0 pts_time: 1\n[Parsed_showinfo_1] n: 1 pts_time: 2\n"],
        [progress_output],
    )
    monkeypatch.setattr(
        "app.infrastructure.video_probe.asyncio.create_subprocess_exec",
        _process_factory(process),
    )
    result = await run_cut_detector(timeout_seconds=1)
    assert result.cut_count == 2
    assert result.cut_timestamps_seconds == ("1", "2")


@pytest.mark.asyncio
async def test_detector_parses_split_and_unterminated_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _CompletedProcess(
        [b"[Parsed_show", b"info_1] n: 0 pts_time: 1\nnoise\n[Parsed_showinfo_1] n: 1 pts_time: 2"],
        [b"fra", b"me=2\nprogress=", b"end"],
    )
    monkeypatch.setattr(
        "app.infrastructure.video_probe.asyncio.create_subprocess_exec",
        _process_factory(process),
    )
    result = await run_cut_detector(timeout_seconds=1)
    assert result.cut_timestamps_seconds == ("1", "2")


def test_logical_lines_handles_chunks_and_final_unterminated_line() -> None:
    lines: list[str] = []
    parser = LogicalLines(lines.append)
    parser.feed(b"fir")
    parser.feed(b"st\nsecond\nthi")
    parser.feed(b"rd\n\xff")
    parser.finish()
    assert lines == ["first", "second", "third", "\ufffd"]


@pytest.mark.asyncio
async def test_cut_detector_does_not_invent_a_rate_without_video_or_duration() -> None:
    measurement = await FfmpegVideoCutDetector().detect(
        Path("not-needed-without-video"),
        asset_id=uuid4(),
        duration_seconds=None,
        has_video_stream=False,
    )

    assert measurement.cut_count == 0
    assert measurement.cuts_per_minute is None


def test_cut_rate_uses_exact_decimal_arithmetic_and_never_divides_by_zero() -> None:
    assert calculate_cuts_per_minute(2, "60") == "2"
    assert calculate_cuts_per_minute(2, "30") == "4"
    assert calculate_cuts_per_minute(2, "2.5") == "48"
    assert calculate_cuts_per_minute(2, "0") is None
    assert calculate_cuts_per_minute(2, None) is None


@pytest.mark.asyncio
async def test_cut_detector_timeout_terminates_and_reaps_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _BlockingProcess()
    monkeypatch.setattr(
        "app.infrastructure.video_probe.asyncio.create_subprocess_exec",
        _process_factory(process),
    )

    with pytest.raises(VideoMeasurementTransientError, match="ffmpeg timed out"):
        await FfmpegVideoCutDetector(timeout_seconds=0.001).detect(
            Path("fixture.mp4"),
            asset_id=uuid4(),
            duration_seconds="1",
            has_video_stream=True,
        )

    assert process.terminated and process.reaped


@pytest.mark.asyncio
async def test_cut_detector_cancellation_terminates_and_reaps_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _BlockingProcess()
    monkeypatch.setattr(
        "app.infrastructure.video_probe.asyncio.create_subprocess_exec",
        _process_factory(process),
    )
    task = asyncio.create_task(
        FfmpegVideoCutDetector(timeout_seconds=10).detect(
            Path("fixture.mp4"),
            asset_id=uuid4(),
            duration_seconds="1",
            has_video_stream=True,
        )
    )
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert process.terminated and process.reaped


async def _make_color_segments(video: Path, colors: tuple[str, ...]) -> None:
    inputs: list[str] = []
    filters: list[str] = []
    for index, color in enumerate(colors):
        inputs.extend(("-f", "lavfi", "-i", f"color=c={color}:s=160x120:r=25:d=1"))
        filters.append(f"[{index}:v]")
    await _run_ffmpeg(
        *inputs,
        "-filter_complex",
        f"{''.join(filters)}concat=n={len(colors)}:v=1:a=0,format=yuv420p[v]",
        "-map",
        "[v]",
        "-c:v",
        "mpeg4",
        str(video),
    )


async def _run_ffmpeg(*args: str) -> None:
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        *args,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert await process.wait() == 0


class _BlockingProcess:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.stdout = _closed_reader()
        self.stderr = _closed_reader()
        self._completed = asyncio.Event()
        self.terminated = False
        self.reaped = False

    async def wait(self) -> int:
        await self._completed.wait()
        self.reaped = True
        return 0

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0
        self._completed.set()

    def kill(self) -> None:
        self.returncode = 0
        self._completed.set()


class _CompletedProcess:
    def __init__(self, stderr_chunks: list[bytes], stdout_chunks: list[bytes]) -> None:
        self.returncode = 0
        self.stdout = _reader(stdout_chunks)
        self.stderr = _reader(stderr_chunks)

    async def wait(self) -> int:
        return 0


def _reader(chunks: list[bytes]) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    for chunk in chunks:
        reader.feed_data(chunk)
    reader.feed_eof()
    return reader


def _closed_reader() -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_eof()
    return reader


def _process_factory(process: _BlockingProcess | _CompletedProcess):
    async def create_process(
        *args: object, **kwargs: object
    ) -> _BlockingProcess | _CompletedProcess:
        _ = args, kwargs
        return process

    return create_process
