"""Bounded local frame/OCR producer; no provider URL or public storage access."""

import asyncio
import base64
import shutil
import tempfile
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

from app.config import get_settings
from app.content.media_measurements import MaterializedStoredObject, VideoMeasurementIntegrityError
from app.creator_studio.contracts import StudioUnavailable
from app.infrastructure.object_storage import S3ObjectStorage
from app.infrastructure.video_probe import FfprobeVideoProbe, run_video_tool


async def inspect_local_video(path: Path, asset_id: UUID) -> tuple[dict[str, object], list[str]]:
    probe = await FfprobeVideoProbe().inspect(path, asset_id=asset_id)
    duration = float(probe.duration_seconds or 0)
    if not probe.has_video_stream or not 0 < duration <= 180:
        raise StudioUnavailable("unsupported_video")
    frames: list[str] = []
    observations: list[dict[str, object]] = []
    runtime = None
    ocr_error = None
    tessdata = get_settings().creator_studio_tessdata_dir
    language_args = ("--tessdata-dir", str(tessdata)) if tessdata else ()
    try:
        version, _ = await run_video_tool("tesseract", "--version", timeout_seconds=5)
        runtime = version.splitlines()[0][:160]
        languages, _ = await run_video_tool(
            "tesseract", *language_args, "--list-langs", timeout_seconds=5
        )
        if not {"rus", "eng"}.issubset(set(languages.splitlines())):
            ocr_error = "ocr_language_unavailable"
    except Exception:
        ocr_error = "ocr_runtime_unavailable"
    with tempfile.TemporaryDirectory(prefix="studio-frames-") as temporary:
        for index in range(6):
            timestamp = min(duration / 2, 0.1) + index * max(0, duration - 0.2) / 6
            destination = Path(temporary) / f"frame-{index}.jpg"
            await run_video_tool(
                "ffmpeg",
                "-protocol_whitelist",
                "file,pipe",
                "-v",
                "error",
                "-nostdin",
                "-threads",
                "1",
                "-ss",
                str(timestamp),
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-vf",
                "scale=640:640:force_original_aspect_ratio=decrease",
                "-threads",
                "1",
                str(destination),
                timeout_seconds=30,
            )
            if not destination.exists():
                continue
            if destination.stat().st_size > 500000:
                raise StudioUnavailable("frame_budget")
            frames.append(base64.b64encode(destination.read_bytes()).decode())
            text = None
            frame_error = ocr_error
            if runtime and not ocr_error:
                try:
                    raw, _ = await run_video_tool(
                        "tesseract",
                        str(destination),
                        "stdout",
                        *language_args,
                        "-l",
                        "rus+eng",
                        "--psm",
                        "3",
                        timeout_seconds=20,
                    )
                    text = raw.strip()[:2000]
                except Exception:
                    frame_error = "ocr_frame_failed"
            observations.append(
                {
                    "timestamp_seconds": round(timestamp, 3),
                    "ocr_text": text,
                    "ocr_state": "failed" if frame_error else "observed",
                    "ocr_error": frame_error,
                }
            )
    if not frames:
        raise StudioUnavailable("frames_unavailable")
    return {
        "producer": "studio-local-frames-v2-rus-eng",
        "ocr_runtime": runtime,
        "ocr_language": "rus+eng",
        "ocr_error": ocr_error,
        "duration_seconds": duration,
        "has_audio": probe.has_audio_stream,
        "frames": observations,
        "ocr_complete": runtime is not None
        and ocr_error is None
        and all(row["ocr_text"] is not None for row in observations),
    }, frames


@asynccontextmanager
async def materialize_studio_source(
    storage: S3ObjectStorage, asset: dict[str, object]
) -> AsyncGenerator[Path]:
    size = int(str(asset["byte_size"]))
    if not 0 < size <= 100 * 1024 * 1024:
        raise StudioUnavailable("media_budget")
    with tempfile.TemporaryDirectory(prefix="studio-source-") as temporary:
        source = Path(temporary) / "source.mp4"
        materialized = await storage.download_to_file(
            str(asset["storage_key"]), source, max_bytes=size
        )
        if materialized.byte_size != size or materialized.sha256 != asset["sha256"]:
            raise VideoMeasurementIntegrityError("Stored source integrity failed")
        yield source


class LocalStudioSource:
    """Reuse verified bytes for canonical STT without a second object-store download."""

    def __init__(self, source: Path, key: str, size: int, digest: str) -> None:
        self.source, self.key, self.size, self.digest = source, key, size, digest

    async def download_to_file(
        self, storage_key: str, destination: Path, *, max_bytes: int
    ) -> MaterializedStoredObject:
        if storage_key != self.key or self.size > max_bytes:
            raise VideoMeasurementIntegrityError("Cached source identity mismatch")
        await asyncio.to_thread(shutil.copyfile, self.source, destination)
        return MaterializedStoredObject(byte_size=self.size, sha256=self.digest)
