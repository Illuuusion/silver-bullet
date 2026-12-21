"""Small JPEG previews from local acquisition bytes; no URL or network input."""

from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from app.content.media_acquisition import DownloadedMedia
from app.infrastructure.ffmpeg_media_intelligence import MediaInspectionError, run_media_command
from app.infrastructure.media_formats import UnsupportedMedia, media_format


class FfmpegReelPreview:
    async def create(self, source: Path) -> DownloadedMedia:
        try:
            media_format(source)
        except UnsupportedMedia:
            raise MediaInspectionError("unsupported media format") from None
        with NamedTemporaryFile(suffix=".jpg", prefix="reel-preview-", delete=False) as target:
            path = Path(target.name)
        try:
            await run_media_command(
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-threads",
                "1",
                "-max_alloc",
                "67108864",
                "-protocol_whitelist",
                "file,pipe",
                "-max_pixels",
                "16777216",
                "-timelimit",
                "8",
                "-i",
                str(source),
                "-map",
                "0:v:0",
                "-frames:v",
                "1",
                "-vf",
                "scale=360:640:force_original_aspect_ratio=decrease",
                "-threads",
                "1",
                "-q:v",
                "4",
                "-fs",
                "1048576",
                str(path),
                timeout_seconds=10,
            )
            data = path.read_bytes()
            if not data or len(data) > 1_048_576 or not data.startswith(b"\xff\xd8\xff"):
                raise ValueError("invalid_preview")
            return DownloadedMedia(path, "image/jpeg", len(data), sha256(data).hexdigest())
        except BaseException:
            path.unlink(missing_ok=True)
            raise
