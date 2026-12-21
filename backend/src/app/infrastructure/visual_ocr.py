"""Offline FFmpeg PNG extraction and local Tesseract OCR adapters."""

import asyncio
import errno
import json
import re
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from typing import cast

from app.content.media_measurements import VideoMeasurementCorruptMediaError
from app.content.visual_ocr import (
    VisualOcrConfigurationError,
    VisualOcrOutputError,
    VisualOcrTransientError,
    sample_timestamps,
)
from app.infrastructure.media_execution import media_process_command, media_process_environment
from app.infrastructure.video_probe import run_video_tool

_MAX_OUTPUT_BYTES = 65536
_VERSION = re.compile(rb"^tesseract 5\.5\.3(?:\r?\n|$)")
_PERMANENT_EXEC_ERRNOS = frozenset(
    {errno.ENOENT, errno.EACCES, errno.ENOEXEC, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG}
)


class FfprobeFrameSamplingProbe:
    """V2 caps requested positions at the final decoded video frame, not container end."""

    async def timestamps(self, source: Path, duration: Decimal) -> tuple[Decimal, ...]:
        candidates = sample_timestamps(duration)
        raw, _ = await run_video_tool(
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "frame=best_effort_timestamp_time",
            "-of",
            "json",
            str(source),
            timeout_seconds=45,
        )
        try:
            payload: object = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError
            frames = cast(dict[str, object], payload)["frames"]
            if not isinstance(frames, list) or not frames:
                raise ValueError
            timestamps: list[Decimal] = []
            for frame in cast(list[object], frames):
                if not isinstance(frame, dict):
                    raise ValueError
                value = cast(dict[str, object], frame)["best_effort_timestamp_time"]
                if not isinstance(value, str):
                    raise ValueError
                timestamps.append(Decimal(value))
            if any(not value.is_finite() or not 0 <= value <= duration for value in timestamps):
                raise ValueError
            if timestamps != sorted(timestamps):
                raise ValueError
            # ffprobe prints six decimal places. Round down for the seek request,
            # so formatting cannot place it after the actual decoded frame.
            last = timestamps[-1].quantize(Decimal("0.001"), rounding=ROUND_DOWN)
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise VideoMeasurementCorruptMediaError(
                "decoded video frame timing is invalid"
            ) from error
        return tuple(sorted({min(candidate, last) for candidate in candidates}))


class FfmpegPngFrameExtractor:
    def __init__(self, *, timeout_seconds: float = 15.0) -> None:
        self._timeout = timeout_seconds

    async def extract(self, source: Path, timestamp: Decimal, destination: Path) -> None:
        await run_video_tool(
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-ss",
            format(timestamp, "f"),
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-vf",
            "scale=w='min(1920,iw)':h='min(1920,ih)':force_original_aspect_ratio=decrease",
            "-frames:v",
            "1",
            "-y",
            str(destination),
            timeout_seconds=self._timeout,
        )
        if not destination.is_file() or destination.stat().st_size == 0:
            raise VisualOcrOutputError("FFmpeg did not produce a sampled frame")


class TesseractOpticalTextRecognizer:
    def __init__(self, *, executable: str = "tesseract", timeout_seconds: float = 10.0) -> None:
        self._executable = executable
        self._timeout = timeout_seconds

    async def validate(self) -> None:
        version = await _run(self._executable, "--version", timeout_seconds=5)
        if _VERSION.match(version) is None:
            raise VisualOcrConfigurationError(
                "Tesseract runtime version does not match OCR identity"
            )
        languages = await _run(self._executable, "--list-langs", timeout_seconds=5)
        if b"eng" not in languages.splitlines():
            raise VisualOcrConfigurationError("Tesseract English language data is unavailable")

    async def recognize(self, frame_path: Path) -> str:
        raw = await _run(
            self._executable,
            str(frame_path),
            "stdout",
            "-l",
            "eng",
            "--psm",
            "3",
            timeout_seconds=self._timeout,
        )
        try:
            return raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as error:
            raise VisualOcrOutputError("Tesseract returned malformed text encoding") from error


async def _run(executable: str, *args: str, timeout_seconds: float) -> bytes:
    try:
        process = await asyncio.create_subprocess_exec(
            *media_process_command(executable, *args),
            env=media_process_environment(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as error:
        if error.errno in _PERMANENT_EXEC_ERRNOS:
            raise VisualOcrConfigurationError(
                "Tesseract executable is invalid or unavailable"
            ) from error
        # Resource errors (EAGAIN/ENOMEM/EMFILE/ENFILE) and unknown launch
        # failures are retryable; an unclassified errno is not proof of bad config.
        raise VisualOcrTransientError("OCR process could not be started") from error

    async def drain(stream: asyncio.StreamReader | None) -> tuple[bytes, bool]:
        if stream is None:
            return b"", False
        result = bytearray()
        overflow = False
        while chunk := await stream.read(8192):
            remaining = _MAX_OUTPUT_BYTES - len(result)
            result.extend(chunk[:remaining])
            overflow |= len(chunk) > remaining
        return bytes(result), overflow

    stdout_task = asyncio.create_task(drain(process.stdout))
    stderr_task = asyncio.create_task(drain(process.stderr))
    try:
        await asyncio.wait_for(
            asyncio.gather(process.wait(), stdout_task, stderr_task), timeout_seconds
        )
    except (TimeoutError, asyncio.CancelledError) as error:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 1)
            except TimeoutError:
                process.kill()
                await process.wait()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        if isinstance(error, asyncio.CancelledError):
            raise
        raise VisualOcrTransientError("OCR process timed out") from error
    output, stdout_overflow = stdout_task.result()
    _, stderr_overflow = stderr_task.result()
    # A completed command can fail for transient runtime reasons. Version and
    # language configuration are established separately by validate().
    if process.returncode != 0:
        raise VisualOcrTransientError("OCR process failed")
    if stdout_overflow or stderr_overflow:
        raise VisualOcrOutputError("OCR process output exceeded safe limit")
    return output
