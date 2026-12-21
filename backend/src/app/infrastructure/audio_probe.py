"""One-pass FFmpeg audio level and silence measurement."""

import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import cast
from uuid import UUID

from app.content.audio_measurements import (
    MAX_AUDIO_DURATION_SECONDS,
    AudioTechnicalMeasurementV1,
    unavailable_audio,
)
from app.content.media_measurements import VideoMeasurementCorruptMediaError
from app.infrastructure.video_probe import (
    FfprobeVideoProbe,
    parse_video_technical_measurement,
    run_video_tool,
)

SILENCE_THRESHOLD_DBFS = -50
SILENCE_MIN_DURATION_SECONDS = Decimal("0.25")
_TIMESTAMP = r"-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_SILENCE_LOG = re.compile(r"^\[(?:Parsed_)?silencedetect(?:_\d+)? @ [^\]]+\] (.*)$")
_SILENCE_EVENT = re.compile(
    rf"^silence_(start|end):\s*({_TIMESTAMP})(?: \| silence_duration: {_TIMESTAMP})?$"
)
_RMS = re.compile(r"mean_volume:\s*(-?\d+(?:\.\d+)?|-inf) dB")
_PEAK = re.compile(r"max_volume:\s*(-?\d+(?:\.\d+)?|-inf) dB")
_SAMPLES = re.compile(r"^\[Parsed_volumedetect_\d+ @ [^\]]+\] n_samples: (\d+)$", re.M)


class FfmpegAudioAnalyzer:
    def __init__(self, *, timeout_seconds: float = 60.0) -> None:
        self._timeout_seconds = timeout_seconds
        self._probe = FfprobeVideoProbe()

    async def analyze(self, local_path: Path, *, asset_id: UUID) -> AudioTechnicalMeasurementV1:
        payload = await self._probe.inspect_payload(local_path)
        technical = parse_video_technical_measurement(payload, asset_id=asset_id)
        if not technical.has_audio_stream:
            return unavailable_audio(asset_id)
        sample_rate, channel_count = first_audio_parameters(payload)
        if technical.duration_seconds is None:
            raise VideoMeasurementCorruptMediaError("media duration is unavailable for audio bound")
        if Decimal(technical.duration_seconds) > MAX_AUDIO_DURATION_SECONDS:
            raise VideoMeasurementCorruptMediaError(
                "media exceeds audio measurement duration bound"
            )
        stdout, stderr = await run_video_tool(
            "ffmpeg",
            "-hide_banner",
            "-nostats",
            "-v",
            "info",
            "-progress",
            "pipe:1",
            "-i",
            str(local_path),
            "-map",
            "0:a:0",
            "-vn",
            "-af",
            "asetpts=N/SR/TB,"
            f"silencedetect=noise={SILENCE_THRESHOLD_DBFS}dB:d={SILENCE_MIN_DURATION_SECONDS},"
            "volumedetect",
            "-f",
            "null",
            "-",
            timeout_seconds=self._timeout_seconds,
        )
        return parse_audio_output(
            stdout,
            stderr,
            asset_id=asset_id,
            sample_rate=sample_rate,
            channel_count=channel_count,
        )


def first_audio_parameters(payload: dict[str, object]) -> tuple[int, int]:
    raw_streams = payload.get("streams")
    if not isinstance(raw_streams, list):
        raise VideoMeasurementCorruptMediaError("ffprobe omitted audio streams")
    for raw_stream in cast(list[object], raw_streams):
        if not isinstance(raw_stream, dict):
            continue
        typed_stream = cast(dict[str, object], raw_stream)
        if typed_stream.get("codec_type") != "audio":
            continue
        raw_rate = typed_stream.get("sample_rate")
        if not isinstance(raw_rate, str) or not raw_rate.isascii() or not raw_rate.isdecimal():
            raise VideoMeasurementCorruptMediaError("ffprobe audio sample rate is invalid")
        sample_rate = int(raw_rate)
        if sample_rate <= 0:
            raise VideoMeasurementCorruptMediaError("ffprobe audio sample rate is invalid")
        channel_count = typed_stream.get("channels")
        if (
            not isinstance(channel_count, int)
            or isinstance(channel_count, bool)
            or channel_count <= 0
        ):
            raise VideoMeasurementCorruptMediaError("ffprobe audio channel count is invalid")
        return sample_rate, channel_count
    raise VideoMeasurementCorruptMediaError("ffprobe omitted selected audio stream")


def parse_audio_output(
    stdout: str, stderr: str, *, asset_id: UUID, sample_rate: int, channel_count: int
) -> AudioTechnicalMeasurementV1:
    progress = [line for line in stdout.splitlines() if line.startswith("progress=")]
    if not progress or not stdout.strip().endswith("progress=end"):
        raise VideoMeasurementCorruptMediaError("ffmpeg audio progress is incomplete")
    if progress.count("progress=end") != 1 or progress[-1] != "progress=end":
        raise VideoMeasurementCorruptMediaError("ffmpeg audio progress is malformed")
    if sample_rate <= 0 or channel_count <= 0:
        raise VideoMeasurementCorruptMediaError("audio sample rate or channel count is invalid")
    samples = _SAMPLES.findall(stderr)
    rms = _RMS.findall(stderr)
    peaks = _PEAK.findall(stderr)
    if (
        not samples
        or stderr.count("n_samples:") != len(samples)
        or any(int(sample) != 0 for sample in samples[:-1])
        or int(samples[-1]) <= 0
        or len(rms) != 1
        or len(peaks) != 1
    ):
        raise VideoMeasurementCorruptMediaError("ffmpeg audio level summary is malformed")
    total_channel_samples = int(samples[-1])
    if total_channel_samples % channel_count:
        raise VideoMeasurementCorruptMediaError("ffmpeg audio sample count is inconsistent")
    sample_frames = total_channel_samples // channel_count
    duration = Decimal(sample_frames) / Decimal(sample_rate)
    if duration > MAX_AUDIO_DURATION_SECONDS:
        raise VideoMeasurementCorruptMediaError("decoded audio exceeds duration bound")
    previous_end = Decimal(0)
    silent = Decimal(0)
    open_start: Decimal | None = None
    for line in stderr.splitlines():
        if "silence_start" not in line and "silence_end" not in line:
            continue
        log = _SILENCE_LOG.fullmatch(line)
        event = _SILENCE_EVENT.fullmatch(log.group(1)) if log is not None else None
        if event is None:
            raise VideoMeasurementCorruptMediaError("ffmpeg silence marker is malformed")
        timestamp = Decimal(event.group(2))
        if timestamp < 0 or timestamp > duration:
            raise VideoMeasurementCorruptMediaError("ffmpeg silence timestamp is invalid")
        if event.group(1) == "start":
            if open_start is not None or timestamp < previous_end:
                raise VideoMeasurementCorruptMediaError("ffmpeg silence event order is invalid")
            open_start = timestamp
        else:
            if open_start is None or timestamp < open_start:
                raise VideoMeasurementCorruptMediaError("ffmpeg silence event order is invalid")
            silent += timestamp - open_start
            previous_end = timestamp
            open_start = None
    if open_start is not None:
        raise VideoMeasurementCorruptMediaError("ffmpeg silence interval is incomplete")
    if silent < 0 or silent > duration:
        raise VideoMeasurementCorruptMediaError("ffmpeg silence exceeds audio duration")
    fraction = silent / duration
    full_silence = fraction == 1
    try:
        rms_value = Decimal(rms[0])
        peak_value = Decimal(peaks[0])
    except InvalidOperation as error:
        raise VideoMeasurementCorruptMediaError("ffmpeg audio level is invalid") from error
    if (not rms_value.is_finite() or not peak_value.is_finite()) and not full_silence:
        raise VideoMeasurementCorruptMediaError("ffmpeg audio level is unavailable")
    return AudioTechnicalMeasurementV1(
        schema_version=1,
        asset_id=asset_id,
        audio_duration_seconds=format(duration, "f"),
        rms_dbfs=None if full_silence else format(rms_value, "f"),
        peak_dbfs=None if full_silence else format(peak_value, "f"),
        silence_fraction=format(fraction, "f"),
        active_audio_fraction=format(Decimal(1) - fraction, "f"),
    )
