"""Local deterministic FFmpeg media inspection adapter.

The adapter never persists command output or media paths.  It intentionally classifies
non-silent audio as unclassified until a separately validated local classifier is supplied.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from pathlib import Path
from time import monotonic
from typing import Protocol, cast

from app.analytics.content_feature_baselines import (
    AudioClassification,
    AudioStructure,
    CanonicalMediaAsset,
    MediaProbe,
    MediaStructureAnalysis,
    MediaStructureAnalysisError,
    MediaStructureAnalyzer,
    VideoStructure,
)
from app.infrastructure.media_execution import media_process_command, media_process_environment

_FPS_PATTERN = re.compile(r"^(\d+)/(\d+)$")
_SHOWINFO_PATTERN = re.compile(r"\bpts_time:")
_SILENCE_START_PATTERN = re.compile(r"silence_start:\s*([0-9.]+)")
_SILENCE_END_PATTERN = re.compile(r"silence_end:\s*([0-9.]+)")
DEFAULT_MEDIA_ANALYSIS_TIMEOUT_SECONDS = 30.0
DEFAULT_MEDIA_ANALYSIS_DEADLINE_SECONDS = 60.0
_PROCESS_TERMINATION_GRACE_SECONDS = 1.0
_MAX_PROCESS_OUTPUT_BYTES = 1_000_000


class MediaInspectionError(MediaStructureAnalysisError):
    """Raised when a local media file cannot be safely inspected."""


class MediaAnalysisCommandTimeoutError(MediaInspectionError):
    """Raised when one FFmpeg command reaches its own timeout."""


class MediaAnalysisDeadlineExceededError(MediaInspectionError):
    """Raised when the shared media-analysis deadline is exhausted."""


class MediaAnalysisBudget:
    """A monotonic deadline shared by all external commands in one analysis."""

    def __init__(self, deadline: float, clock: Callable[[], float] = monotonic) -> None:
        self._deadline = deadline
        self._clock = clock

    @classmethod
    def start(
        cls, deadline_seconds: float, clock: Callable[[], float] = monotonic
    ) -> MediaAnalysisBudget:
        return cls(clock() + deadline_seconds, clock)

    def command_timeout(self, timeout_seconds: float) -> tuple[float, bool]:
        remaining = self._deadline - self._clock()
        if remaining <= 0:
            raise MediaAnalysisDeadlineExceededError("media analysis deadline exceeded")
        return min(timeout_seconds, remaining), remaining < timeout_seconds


class LocalMediaAssetSource(Protocol):
    async def local_path(self, asset: CanonicalMediaAsset) -> Path | None: ...


class LocalFilesystemMediaAssetSource:
    """Resolve opaque storage keys below one configured local development root."""

    def __init__(self, root: Path) -> None:
        self._root = root.resolve()

    async def local_path(self, asset: CanonicalMediaAsset) -> Path | None:
        candidate = (self._root / asset.storage_key).resolve()
        if self._root not in candidate.parents or not candidate.is_file():
            return None
        return candidate


class FfmpegMediaStructureAnalyzer(MediaStructureAnalyzer):
    """Probe one video asset and derive conservative local deterministic structure."""

    analyzer_version = "ffprobe-ffmpeg-v1"
    scene_threshold = Decimal("0.30")

    def __init__(
        self,
        source: LocalMediaAssetSource,
        *,
        timeout_seconds: float = DEFAULT_MEDIA_ANALYSIS_TIMEOUT_SECONDS,
        deadline_seconds: float = DEFAULT_MEDIA_ANALYSIS_DEADLINE_SECONDS,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._source = source
        self._timeout_seconds = timeout_seconds
        self._deadline_seconds = deadline_seconds
        self._clock = clock

    async def analyze(
        self, media_assets: tuple[CanonicalMediaAsset, ...]
    ) -> MediaStructureAnalysis | None:
        budget = MediaAnalysisBudget.start(self._deadline_seconds, self._clock)
        asset = next((item for item in media_assets if item.media_kind == "video"), None)
        if asset is None:
            return None
        path = await self._source.local_path(asset)
        if path is None:
            return None
        probe = await probe_media(path, timeout_seconds=self._timeout_seconds, budget=budget)
        audio = await analyze_audio(
            path, probe, timeout_seconds=self._timeout_seconds, budget=budget
        )
        video = await analyze_video_structure(
            path,
            probe,
            self.scene_threshold,
            timeout_seconds=self._timeout_seconds,
            budget=budget,
        )
        return MediaStructureAnalysis(probe, audio, video, self.analyzer_version)


async def probe_media(
    path: Path,
    *,
    timeout_seconds: float = DEFAULT_MEDIA_ANALYSIS_TIMEOUT_SECONDS,
    budget: MediaAnalysisBudget | None = None,
) -> MediaProbe:
    timeout_seconds, deadline_limited = _command_timeout(timeout_seconds, budget)
    stdout, _ = await _run(
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type,width,height,r_frame_rate",
        "-of",
        "json",
        str(path),
        timeout_seconds=timeout_seconds,
        deadline_limited=deadline_limited,
    )
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as error:
        raise MediaInspectionError("ffprobe returned malformed output") from error
    return parse_ffprobe_payload(cast(dict[str, object], payload))


def parse_ffprobe_payload(payload: dict[str, object]) -> MediaProbe:
    streams = payload.get("streams")
    if not isinstance(streams, list):
        raise MediaInspectionError("ffprobe output omitted streams")
    stream_values = cast(list[object], streams)
    typed_streams = tuple(
        cast(dict[str, object], stream) for stream in stream_values if isinstance(stream, dict)
    )
    video = next(
        (stream for stream in typed_streams if stream.get("codec_type") == "video"),
        None,
    )
    audio = any(stream.get("codec_type") == "audio" for stream in typed_streams)
    format_value = payload.get("format")
    format_payload = (
        cast(dict[str, object], format_value) if isinstance(format_value, dict) else None
    )
    duration_ms = _duration_ms(format_payload)
    if video is None:
        return MediaProbe(duration_ms, False, audio, None, None, None)
    return MediaProbe(
        duration_ms,
        True,
        audio,
        _positive_int(video.get("width")),
        _positive_int(video.get("height")),
        _fps(video.get("r_frame_rate")),
    )


async def analyze_audio(
    path: Path,
    probe: MediaProbe,
    *,
    timeout_seconds: float = DEFAULT_MEDIA_ANALYSIS_TIMEOUT_SECONDS,
    budget: MediaAnalysisBudget | None = None,
) -> AudioStructure:
    if not probe.has_audio:
        return AudioStructure(AudioClassification.NO_AUDIO)
    if probe.duration_ms is None:
        return AudioStructure(AudioClassification.SILENCE_OR_UNCLASSIFIED)
    timeout_seconds, deadline_limited = _command_timeout(timeout_seconds, budget)
    _, stderr = await _run(
        "ffmpeg",
        "-v",
        "info",
        "-i",
        str(path),
        "-af",
        "silencedetect=noise=-50dB:d=0.25",
        "-f",
        "null",
        "-",
        timeout_seconds=timeout_seconds,
        deadline_limited=deadline_limited,
    )
    silence_ms = _silence_duration_ms(stderr, probe.duration_ms)
    return AudioStructure(
        AudioClassification.SILENCE_OR_UNCLASSIFIED,
        silence_duration_ms=silence_ms,
    )


async def analyze_video_structure(
    path: Path,
    probe: MediaProbe,
    scene_threshold: Decimal,
    *,
    timeout_seconds: float = DEFAULT_MEDIA_ANALYSIS_TIMEOUT_SECONDS,
    budget: MediaAnalysisBudget | None = None,
) -> VideoStructure:
    if not probe.has_video:
        return VideoStructure(None, None, scene_threshold)
    timeout_seconds, deadline_limited = _command_timeout(timeout_seconds, budget)
    _, stderr = await _run(
        "ffmpeg",
        "-v",
        "info",
        "-i",
        str(path),
        "-vf",
        f"select='gt(scene,{scene_threshold})',showinfo",
        "-f",
        "null",
        "-",
        timeout_seconds=timeout_seconds,
        deadline_limited=deadline_limited,
    )
    cut_count = len(_SHOWINFO_PATTERN.findall(stderr))
    return VideoStructure(
        cut_count,
        cuts_per_minute(cut_count, probe.duration_ms),
        scene_threshold,
    )


async def _run(
    *command: str,
    timeout_seconds: float = DEFAULT_MEDIA_ANALYSIS_TIMEOUT_SECONDS,
    deadline_limited: bool = False,
) -> tuple[str, str]:
    try:
        process = await asyncio.create_subprocess_exec(
            *media_process_command(*command),
            env=media_process_environment(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as error:
        raise MediaInspectionError("ffmpeg tooling is unavailable") from error
    stdout_task = asyncio.create_task(_read_bounded(process.stdout))
    stderr_task = asyncio.create_task(_read_bounded(process.stderr))
    try:
        await asyncio.wait_for(process.wait(), timeout_seconds)
    except TimeoutError as error:
        await _terminate_and_reap(process)
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        if deadline_limited:
            raise MediaAnalysisDeadlineExceededError("media analysis deadline exceeded") from error
        raise MediaAnalysisCommandTimeoutError("media inspection timed out") from error
    except asyncio.CancelledError:
        await _terminate_and_reap(process)
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        raise
    stdout_result, stderr_result = await asyncio.gather(stdout_task, stderr_task)
    stdout, stdout_truncated = stdout_result
    stderr, stderr_truncated = stderr_result
    if stdout_truncated or stderr_truncated:
        raise MediaInspectionError("media inspection output exceeded the safe limit")
    if process.returncode != 0:
        raise MediaInspectionError("media inspection failed")
    return stdout.decode(errors="replace"), stderr.decode(errors="replace")


def _command_timeout(
    timeout_seconds: float, budget: MediaAnalysisBudget | None
) -> tuple[float, bool]:
    if budget is None:
        return timeout_seconds, False
    return budget.command_timeout(timeout_seconds)


async def _read_bounded(stream: asyncio.StreamReader | None) -> tuple[bytes, bool]:
    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    retained = 0
    truncated = False
    while chunk := await stream.read(65_536):
        remaining = _MAX_PROCESS_OUTPUT_BYTES - retained
        if remaining > 0:
            chunks.append(chunk[:remaining])
            retained += min(len(chunk), remaining)
        if len(chunk) > remaining:
            truncated = True
    return b"".join(chunks), truncated


async def _terminate_and_reap(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        process.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), _PROCESS_TERMINATION_GRACE_SECONDS)
    except TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            return
        await asyncio.wait_for(process.wait(), _PROCESS_TERMINATION_GRACE_SECONDS)


def _duration_ms(format_payload: dict[str, object] | None) -> int | None:
    if format_payload is None:
        return None
    duration = format_payload.get("duration")
    if not isinstance(duration, str):
        return None
    try:
        milliseconds = Decimal(duration) * 1000
    except InvalidOperation:
        return None
    return int(milliseconds) if milliseconds >= 0 else None


def _positive_int(value: object) -> int | None:
    return value if isinstance(value, int) and value > 0 else None


def _fps(value: object) -> Decimal | None:
    if not isinstance(value, str):
        return None
    match = _FPS_PATTERN.fullmatch(value)
    if match is None or match.group(2) == "0":
        return None
    return Decimal(match.group(1)) / Decimal(match.group(2))


def _silence_duration_ms(stderr: str, duration_ms: int) -> int:
    starts = [Decimal(value) for value in _SILENCE_START_PATTERN.findall(stderr)]
    ends = [Decimal(value) for value in _SILENCE_END_PATTERN.findall(stderr)]
    duration = sum((end - start for start, end in zip(starts, ends, strict=False)), Decimal())
    return min(duration_ms, max(0, int(duration * 1000)))


def cuts_per_minute(cut_count: int, duration_ms: int | None) -> Decimal | None:
    if duration_ms is None:
        return None
    if duration_ms == 0:
        return Decimal(0)
    return (Decimal(cut_count) * 60_000) / Decimal(duration_ms)


async def run_media_command(*command: str, timeout_seconds: float) -> tuple[str, str]:
    """Shared bounded subprocess runner for local media processing."""
    return await _run(*command, timeout_seconds=timeout_seconds)
