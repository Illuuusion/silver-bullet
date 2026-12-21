import asyncio
import os
import signal
import sys
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest

from app.analytics.content_feature_baselines import (
    AudioClassification,
    CanonicalMediaAsset,
    MediaProbe,
)
from app.infrastructure.ffmpeg_media_intelligence import (
    FfmpegMediaStructureAnalyzer,
    LocalFilesystemMediaAssetSource,
    MediaAnalysisBudget,
    MediaAnalysisCommandTimeoutError,
    MediaAnalysisDeadlineExceededError,
    MediaInspectionError,
    _run,  # pyright: ignore[reportPrivateUsage]
    analyze_audio,
    analyze_video_structure,
    cuts_per_minute,
    parse_ffprobe_payload,
    probe_media,
)


class FakeMediaSource:
    async def local_path(self, asset: CanonicalMediaAsset) -> Path | None:
        return Path("video.mp4")


class FakeProcess:
    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", *, waits: bool = False) -> None:
        self.stdout = _reader(stdout)
        self.stderr = _reader(stderr)
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self._done = asyncio.Event()
        if not waits:
            self.returncode = 0
            self._done.set()

    async def wait(self) -> int:
        await self._done.wait()
        return self.returncode or 0

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15
        self._done.set()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self._done.set()


def _reader(value: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(value)
    reader.feed_eof()
    return reader


def test_ffprobe_payload_maps_video_and_audio_streams() -> None:
    probe = parse_ffprobe_payload(
        {
            "format": {"duration": "12.500"},
            "streams": [
                {
                    "codec_type": "video",
                    "width": 1080,
                    "height": 1920,
                    "r_frame_rate": "30000/1001",
                },
                {"codec_type": "audio"},
            ],
        }
    )

    assert probe.duration_ms == 12_500
    assert (probe.has_video, probe.has_audio, probe.width, probe.height) == (
        True,
        True,
        1080,
        1920,
    )
    assert probe.fps == Decimal("30000") / Decimal("1001")


def test_ffprobe_payload_maps_video_without_audio_and_rejects_malformed_output() -> None:
    probe = parse_ffprobe_payload(
        {"format": {"duration": "0"}, "streams": [{"codec_type": "video"}]}
    )

    assert (probe.duration_ms, probe.has_video, probe.has_audio) == (0, True, False)
    with pytest.raises(MediaInspectionError):
        parse_ffprobe_payload({"format": {}})


@pytest.mark.asyncio
async def test_no_audio_is_not_inferred_from_transcript_availability() -> None:
    audio = await analyze_audio(
        Path("unused"),
        MediaProbe(1_000, True, False, None, None, None),
    )

    assert audio.classification == AudioClassification.NO_AUDIO


def test_cut_rate_handles_zero_and_normal_duration() -> None:
    assert cuts_per_minute(0, 0) == Decimal(0)
    assert cuts_per_minute(4, 12_000) == Decimal(20)


@pytest.mark.asyncio
async def test_local_media_source_resolves_only_files_below_its_root(tmp_path: Path) -> None:
    media_path = tmp_path / "assets" / "video.mp4"
    media_path.parent.mkdir()
    media_path.write_bytes(b"demo")
    source = LocalFilesystemMediaAssetSource(tmp_path)
    asset = CanonicalMediaAsset(UUID(int=1), "assets/video.mp4", "video", "video/mp4")
    escaped = CanonicalMediaAsset(UUID(int=2), "../outside.mp4", "video", "video/mp4")

    assert await source.local_path(asset) == media_path
    assert await source.local_path(escaped) is None


@pytest.mark.asyncio
async def test_ffprobe_and_ffmpeg_analysis_complete_with_bounded_subprocesses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    processes = [
        FakeProcess(
            b'{"format":{"duration":"1"},"streams":['
            b'{"codec_type":"video"},{"codec_type":"audio"}]}'
        ),
        FakeProcess(stderr=b"silence_start: 0\nsilence_end: 0.2\n"),
        FakeProcess(stderr=b"pts_time:0.2\npts_time:0.8\n"),
    ]
    commands: list[tuple[str, ...]] = []

    async def create_process(*args: str, **kwargs: object) -> FakeProcess:
        commands.append(args)
        return processes.pop(0)

    monkeypatch.setattr(
        "app.infrastructure.ffmpeg_media_intelligence.asyncio.create_subprocess_exec",
        create_process,
    )

    probe = await probe_media(Path("video.mp4"), timeout_seconds=1)
    audio = await analyze_audio(Path("video.mp4"), probe, timeout_seconds=1)
    video = await analyze_video_structure(
        Path("video.mp4"), probe, Decimal("0.30"), timeout_seconds=1
    )

    assert probe.has_video and probe.has_audio
    assert audio.silence_duration_ms == 200
    assert video.cut_count == 2
    assert [command[0] for command in commands] == ["ffprobe", "ffmpeg", "ffmpeg"]


@pytest.mark.asyncio
async def test_subprocess_timeout_terminates_and_reaps_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = FakeProcess(waits=True)

    async def create_process(*args: str, **kwargs: object) -> FakeProcess:
        return process

    monkeypatch.setattr(
        "app.infrastructure.ffmpeg_media_intelligence.asyncio.create_subprocess_exec",
        create_process,
    )

    with pytest.raises(MediaAnalysisCommandTimeoutError, match="timed out"):
        await _run("ffprobe", timeout_seconds=0.001)

    assert process.terminated
    assert process.returncode == -15


@pytest.mark.asyncio
async def test_deadline_limited_subprocess_terminates_and_raises_deadline_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = FakeProcess(waits=True)

    async def create_process(*args: str, **kwargs: object) -> FakeProcess:
        return process

    monkeypatch.setattr(
        "app.infrastructure.ffmpeg_media_intelligence.asyncio.create_subprocess_exec",
        create_process,
    )

    with pytest.raises(MediaAnalysisDeadlineExceededError):
        await _run("ffprobe", timeout_seconds=0.001, deadline_limited=True)

    assert process.terminated
    assert process.returncode == -15


@pytest.mark.asyncio
async def test_subprocess_cancellation_terminates_and_reaps_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = FakeProcess(waits=True)

    async def create_process(*args: str, **kwargs: object) -> FakeProcess:
        return process

    monkeypatch.setattr(
        "app.infrastructure.ffmpeg_media_intelligence.asyncio.create_subprocess_exec",
        create_process,
    )

    task = asyncio.create_task(_run("ffmpeg", timeout_seconds=1))
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert process.terminated
    assert process.returncode == -15


def test_media_analysis_budget_uses_remaining_monotonic_time() -> None:
    now = [100.0]
    budget = MediaAnalysisBudget.start(5, clock=lambda: now[0])

    assert budget.command_timeout(30) == (5, True)
    now[0] = 103.0
    assert budget.command_timeout(30) == (2, True)
    now[0] = 105.0
    with pytest.raises(MediaAnalysisDeadlineExceededError):
        budget.command_timeout(30)


@pytest.mark.asyncio
async def test_analyzer_shares_deadline_across_multiple_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    timeouts: list[float] = []
    responses = iter(
        (
            ('{"format":{"duration":"1"},"streams":['
             '{"codec_type":"video"},{"codec_type":"audio"}]}', ""),
            ("", "silence_start: 0\nsilence_end: 0.2\n"),
            ("", "pts_time:0.2\n"),
        )
    )

    async def run(*command: str, timeout_seconds: float, deadline_limited: bool) -> tuple[str, str]:
        timeouts.append(timeout_seconds)
        now[0] += 1
        return next(responses)

    monkeypatch.setattr("app.infrastructure.ffmpeg_media_intelligence._run", run)

    analysis = await FfmpegMediaStructureAnalyzer(
        FakeMediaSource(), timeout_seconds=30, deadline_seconds=5, clock=lambda: now[0]
    ).analyze((CanonicalMediaAsset(UUID(int=1), "opaque/video.mp4", "video", "video/mp4"),))

    assert analysis is not None and analysis.video.cut_count == 1
    assert timeouts == [5, 4, 3]


@pytest.mark.asyncio
async def test_analyzer_does_not_start_another_command_after_deadline_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    timeouts: list[float] = []
    responses = iter(
        (
            ('{"format":{"duration":"1"},"streams":['
             '{"codec_type":"video"},{"codec_type":"audio"}]}', ""),
            ("", "silence_start: 0\nsilence_end: 0.2\n"),
        )
    )

    async def run(*command: str, timeout_seconds: float, deadline_limited: bool) -> tuple[str, str]:
        timeouts.append(timeout_seconds)
        now[0] += 3
        return next(responses)

    monkeypatch.setattr("app.infrastructure.ffmpeg_media_intelligence._run", run)

    analyzer = FfmpegMediaStructureAnalyzer(
        FakeMediaSource(), timeout_seconds=30, deadline_seconds=5, clock=lambda: now[0]
    )
    with pytest.raises(MediaAnalysisDeadlineExceededError):
        await analyzer.analyze(
            (CanonicalMediaAsset(UUID(int=1), "opaque/video.mp4", "video", "video/mp4"),)
        )

    assert timeouts == [5, 2]


@pytest.mark.asyncio
async def test_analyzer_does_not_start_a_second_command_after_first_uses_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    timeouts: list[float] = []

    async def run(*command: str, timeout_seconds: float, deadline_limited: bool) -> tuple[str, str]:
        timeouts.append(timeout_seconds)
        now[0] += 5
        return (
            '{"format":{"duration":"1"},"streams":['
            '{"codec_type":"video"},{"codec_type":"audio"}]}',
            "",
        )

    monkeypatch.setattr("app.infrastructure.ffmpeg_media_intelligence._run", run)

    analyzer = FfmpegMediaStructureAnalyzer(
        FakeMediaSource(), timeout_seconds=30, deadline_seconds=5, clock=lambda: now[0]
    )
    with pytest.raises(MediaAnalysisDeadlineExceededError):
        await analyzer.analyze(
            (CanonicalMediaAsset(UUID(int=1), "opaque/video.mp4", "video", "video/mp4"),)
        )

    assert timeouts == [5]


@pytest.mark.asyncio
@pytest.mark.parametrize("ignore_term", [False, True])
async def test_real_owned_child_cancellation_is_reaped(
    monkeypatch: pytest.MonkeyPatch, ignore_term: bool
) -> None:
    original = asyncio.create_subprocess_exec
    ready: asyncio.Future[asyncio.subprocess.Process] = asyncio.get_running_loop().create_future()
    child: asyncio.subprocess.Process | None = None

    async def create_process(*args: str, **kwargs: object) -> asyncio.subprocess.Process:
        nonlocal child
        _ = args, kwargs
        code = (
            "import signal,time; "
            + ("signal.signal(signal.SIGTERM,signal.SIG_IGN); " if ignore_term else "")
            + "print('READY',flush=True); time.sleep(30)"
        )
        child = await original(
            sys.executable, "-c", code,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        assert child.stdout is not None
        assert await child.stdout.readline() == b"READY\n"
        ready.set_result(child)
        return child

    monkeypatch.setattr(
        "app.infrastructure.ffmpeg_media_intelligence.asyncio.create_subprocess_exec",
        create_process,
    )
    task = asyncio.create_task(_run("ffmpeg", timeout_seconds=10))
    try:
        process = await asyncio.wait_for(ready, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert process.returncode == -(signal.SIGKILL if ignore_term else signal.SIGTERM)
        with pytest.raises(ProcessLookupError):
            os.kill(process.pid, 0)
    finally:
        if not task.done():
            task.cancel()
        if child is not None and child.returncode is None:
            child.kill()
            await child.wait()
        await asyncio.gather(task, return_exceptions=True)
