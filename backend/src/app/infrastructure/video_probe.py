"""Bounded ffprobe adapter for technical video observations only."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import cast
from uuid import UUID

from app.content.media_measurements import (
    VideoCutMeasurementV1,
    VideoMeasurementCorruptMediaError,
    VideoMeasurementTransientError,
    VideoTechnicalMeasurementV1,
)
from app.infrastructure.media_execution import media_process_command, media_process_environment

_RATIONAL = re.compile(r"^(\d+)/(\d+)$")
_SHOWINFO_FRAME = re.compile(r"showinfo_\d+\b.*\bn:\s*\d+")
_SHOWINFO_PTS = re.compile(r"\bpts_time:\s*(\S+)")
_MAX_OUTPUT_BYTES = 1_000_000
_CUT_DIAGNOSTIC_BYTES = 65_536
_MAX_DETECTOR_LINE_BYTES = 65_536
_TERMINATION_GRACE_SECONDS = 1.0
_CUT_SCENE_THRESHOLD = Decimal("0.30")


class FfprobeVideoProbe:
    """Run ffprobe with bounded output and reap it on timeout or cancellation."""

    def __init__(self, *, timeout_seconds: float = 45.0) -> None:
        self._timeout_seconds = timeout_seconds

    async def inspect(self, local_path: Path, *, asset_id: UUID) -> VideoTechnicalMeasurementV1:
        payload = await self.inspect_payload(local_path)
        return parse_video_technical_measurement(payload, asset_id=asset_id)

    async def inspect_payload(self, local_path: Path) -> dict[str, object]:
        output = await self._run(local_path)
        try:
            payload = json.loads(output)
        except json.JSONDecodeError as error:
            raise VideoMeasurementCorruptMediaError("ffprobe returned malformed JSON") from error
        if not isinstance(payload, dict):
            raise VideoMeasurementCorruptMediaError("ffprobe returned a non-object payload")
        return cast(dict[str, object], payload)

    async def _run(self, local_path: Path) -> str:
        stdout, _ = await run_video_tool(
            "ffprobe",
            "-protocol_whitelist",
            "file,pipe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,width,height,avg_frame_rate,r_frame_rate,duration,sample_rate,channels",
            "-of",
            "json",
            str(local_path),
            timeout_seconds=self._timeout_seconds,
        )
        return stdout


class FfmpegVideoCutDetector:
    """Count hard visual transition boundaries with FFmpeg's fixed scene threshold."""

    def __init__(self, *, timeout_seconds: float = 45.0) -> None:
        self._timeout_seconds = timeout_seconds

    async def detect(
        self,
        local_path: Path,
        *,
        asset_id: UUID,
        duration_seconds: str | None,
        has_video_stream: bool,
    ) -> VideoCutMeasurementV1:
        if not has_video_stream:
            return VideoCutMeasurementV1(
                schema_version=1,
                asset_id=asset_id,
                cut_count=0,
                cuts_per_minute=None,
                cut_timestamps_seconds=(),
            )
        result = await run_cut_detector(
            "-v",
            "info",
            "-nostats",
            "-progress",
            "pipe:1",
            "-i",
            str(local_path),
            "-an",
            "-vf",
            f"select='gt(scene,{_CUT_SCENE_THRESHOLD})',showinfo",
            "-f",
            "null",
            "-",
            timeout_seconds=self._timeout_seconds,
        )
        timestamps = result.cut_timestamps_seconds
        if duration_seconds is not None:
            duration = Decimal(duration_seconds)
            if any(Decimal(value) > duration for value in timestamps):
                raise VideoMeasurementCorruptMediaError("cut timestamp exceeds media duration")
        cut_count = len(timestamps)
        return VideoCutMeasurementV1(
            schema_version=1,
            asset_id=asset_id,
            cut_count=cut_count,
            cuts_per_minute=calculate_cuts_per_minute(cut_count, duration_seconds),
            cut_timestamps_seconds=timestamps,
        )


@dataclass(frozen=True)
class CutDetectorOutput:
    cut_count: int
    cut_timestamps_seconds: tuple[str, ...]
    diagnostics: bytes
    stderr_bytes: int


class LogicalLines:
    def __init__(self, on_line: Callable[[str], None]) -> None:
        self._on_line = on_line
        self._pending = bytearray()
        self._discarding = False

    def feed(self, chunk: bytes) -> None:
        parts = chunk.split(b"\n")
        for index, part in enumerate(parts):
            if not self._discarding:
                if len(self._pending) + len(part) <= _MAX_DETECTOR_LINE_BYTES:
                    self._pending.extend(part)
                else:
                    self._discarding = True
            if index < len(parts) - 1:
                if not self._discarding:
                    self._on_line(self._pending.decode("utf-8", errors="replace"))
                self._pending.clear()
                self._discarding = False

    def finish(self) -> None:
        if self._pending and not self._discarding:
            self._on_line(self._pending.decode("utf-8", errors="replace"))


async def run_cut_detector(*args: str, timeout_seconds: float) -> CutDetectorOutput:
    try:
        process = await asyncio.create_subprocess_exec(
            *media_process_command("ffmpeg", *args),
            env=media_process_environment(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as error:
        raise VideoMeasurementTransientError("ffmpeg could not be started") from error

    cut_timestamps: list[str] = []
    snapshot_frame: int | None = None
    terminal_frame: int | None = None
    completed = False
    malformed_progress = False
    diagnostics = bytearray()
    stderr_bytes = 0
    deterministic_failure = False
    malformed_showinfo = [False]

    def on_stderr_line(line: str) -> None:
        nonlocal deterministic_failure
        if _SHOWINFO_FRAME.search(line):
            match = _SHOWINFO_PTS.search(line)
            if match is None:
                malformed_showinfo[0] = True
            else:
                try:
                    timestamp = Decimal(match.group(1))
                except InvalidOperation:
                    malformed_showinfo[0] = True
                else:
                    if (
                        not timestamp.is_finite()
                        or timestamp < 0
                        or (cut_timestamps and timestamp <= Decimal(cut_timestamps[-1]))
                    ):
                        malformed_showinfo[0] = True
                    else:
                        cut_timestamps.append(format(timestamp, "f"))
        if _is_deterministic_media_failure(line):
            deterministic_failure = True

    def on_progress_line(line: str) -> None:
        nonlocal snapshot_frame, terminal_frame, completed, malformed_progress
        if not line.strip():
            return
        if completed:
            malformed_progress = True
            return
        key, separator, value = line.partition("=")
        if not separator:
            return
        if key == "frame":
            if not value.isascii() or not value.isdecimal():
                malformed_progress = True
                return
            frame = int(value)
            if snapshot_frame is not None and snapshot_frame != frame:
                malformed_progress = True
            snapshot_frame = frame
        elif key == "progress":
            if value == "end":
                terminal_frame = snapshot_frame
                completed = True
            elif value != "continue":
                malformed_progress = True
            snapshot_frame = None

    async def drain(stream: asyncio.StreamReader | None, *, is_stderr: bool) -> None:
        nonlocal stderr_bytes
        lines = LogicalLines(on_stderr_line if is_stderr else on_progress_line)
        if stream is None:
            return
        while chunk := await stream.read(65_536):
            if is_stderr:
                stderr_bytes += len(chunk)
                remaining = _CUT_DIAGNOSTIC_BYTES - len(diagnostics)
                diagnostics.extend(chunk[:remaining])
            lines.feed(chunk)
        lines.finish()

    stdout_task = asyncio.create_task(drain(process.stdout, is_stderr=False))
    stderr_task = asyncio.create_task(drain(process.stderr, is_stderr=True))
    try:
        await asyncio.wait_for(
            asyncio.gather(process.wait(), stdout_task, stderr_task), timeout_seconds
        )
    except TimeoutError as error:
        await _terminate_and_reap(process)
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        raise VideoMeasurementTransientError("ffmpeg timed out") from error
    except asyncio.CancelledError:
        await _terminate_and_reap(process)
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        raise
    except OSError as error:
        await _terminate_and_reap(process)
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        raise VideoMeasurementTransientError("ffmpeg output could not be read") from error

    if process.returncode != 0:
        if deterministic_failure:
            raise VideoMeasurementCorruptMediaError("ffmpeg could not inspect stored media")
        raise VideoMeasurementTransientError("ffmpeg failed while inspecting stored media")
    if (
        malformed_progress
        or malformed_showinfo[0]
        or not completed
        or terminal_frame is None
        or terminal_frame != len(cut_timestamps)
    ):
        raise VideoMeasurementCorruptMediaError("ffmpeg returned malformed cut-detector output")
    return CutDetectorOutput(
        len(cut_timestamps), tuple(cut_timestamps), bytes(diagnostics), stderr_bytes
    )


async def run_video_tool(executable: str, *args: str, timeout_seconds: float) -> tuple[str, str]:
    try:
        process = await asyncio.create_subprocess_exec(
            *media_process_command(executable, *args),
            env=media_process_environment(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as error:
        raise VideoMeasurementTransientError(f"{executable} could not be started") from error
    stdout_task = asyncio.create_task(_read_bounded(process.stdout))
    stderr_task = asyncio.create_task(_read_bounded(process.stderr))
    try:
        await asyncio.wait_for(process.wait(), timeout_seconds)
    except TimeoutError as error:
        await _terminate_and_reap(process)
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        raise VideoMeasurementTransientError(f"{executable} timed out") from error
    except asyncio.CancelledError:
        await _terminate_and_reap(process)
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        raise
    stdout_result, stderr_result = await asyncio.gather(stdout_task, stderr_task)
    stdout, stdout_truncated = stdout_result
    stderr, stderr_truncated = stderr_result
    if stdout_truncated or stderr_truncated:
        raise VideoMeasurementCorruptMediaError(f"{executable} output exceeded safe limit")
    decoded_stderr = stderr.decode("utf-8", errors="replace")
    if process.returncode != 0:
        if _is_deterministic_media_failure(decoded_stderr):
            raise VideoMeasurementCorruptMediaError(f"{executable} could not inspect stored media")
        raise VideoMeasurementTransientError(f"{executable} failed while inspecting stored media")
    return stdout.decode("utf-8", errors="replace"), decoded_stderr


def _is_deterministic_media_failure(stderr: str) -> bool:
    lowered = stderr.lower()
    return any(
        marker in lowered
        for marker in (
            "invalid data found",
            "moov atom not found",
            "could not find codec parameters",
            "error while decoding",
            "decoder not found",
            "unknown decoder",
        )
    )


def parse_video_technical_measurement(
    payload: dict[str, object], *, asset_id: UUID
) -> VideoTechnicalMeasurementV1:
    raw_streams = payload.get("streams")
    if not isinstance(raw_streams, list):
        raise VideoMeasurementCorruptMediaError("ffprobe output omitted streams")
    stream_values = cast(list[object], raw_streams)
    streams = [
        cast(dict[str, object], stream) for stream in stream_values if isinstance(stream, dict)
    ]
    video: dict[str, object] | None = None
    for stream in streams:
        if stream.get("codec_type") == "video":
            video = stream
            break
    has_audio = any(stream.get("codec_type") == "audio" for stream in streams)
    if video is None:
        return VideoTechnicalMeasurementV1(
            schema_version=1,
            asset_id=asset_id,
            duration_seconds=_duration(payload, None),
            width=None,
            height=None,
            frame_rate=None,
            has_video_stream=False,
            has_audio_stream=has_audio,
        )
    return VideoTechnicalMeasurementV1(
        schema_version=1,
        asset_id=asset_id,
        duration_seconds=_duration(payload, video),
        width=_positive_int(video.get("width")),
        height=_positive_int(video.get("height")),
        frame_rate=_frame_rate(video),
        has_video_stream=True,
        has_audio_stream=has_audio,
    )


def _duration(payload: dict[str, object], video: dict[str, object] | None) -> str | None:
    format_payload = payload.get("format")
    if isinstance(format_payload, dict):
        typed_format = cast(dict[str, object], format_payload)
        duration = _valid_decimal(typed_format.get("duration"))
        if duration is not None:
            return duration
    return _valid_decimal(video.get("duration")) if video is not None else None


def _valid_decimal(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        return None
    if not parsed.is_finite() or parsed < 0:
        return None
    return format(parsed, "f")


def _frame_rate(stream: dict[str, object]) -> str | None:
    for field in ("avg_frame_rate", "r_frame_rate"):
        value = stream.get(field)
        if not isinstance(value, str):
            continue
        match = _RATIONAL.fullmatch(value)
        if match is None or match.group(2) == "0" or match.group(1) == "0":
            continue
        return f"{int(match.group(1))}/{int(match.group(2))}"
    return None


def _positive_int(value: object) -> int | None:
    return value if isinstance(value, int) and value > 0 else None


def calculate_cuts_per_minute(cut_count: int, duration_seconds: str | None) -> str | None:
    if duration_seconds is None:
        return None
    try:
        duration = Decimal(duration_seconds)
    except InvalidOperation:
        return None
    if not duration.is_finite() or duration <= 0:
        return None
    return format((Decimal(cut_count) * Decimal(60)) / duration, "f")


async def _read_bounded(stream: asyncio.StreamReader | None) -> tuple[bytes, bool]:
    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    retained = 0
    truncated = False
    while chunk := await stream.read(65_536):
        remaining = _MAX_OUTPUT_BYTES - retained
        chunks.append(chunk[: max(remaining, 0)])
        retained += min(len(chunk), max(remaining, 0))
        truncated = truncated or len(chunk) > remaining
    return b"".join(chunks), truncated


async def _terminate_and_reap(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        process.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), _TERMINATION_GRACE_SECONDS)
    except TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            return
        await asyncio.wait_for(process.wait(), _TERMINATION_GRACE_SECONDS)
