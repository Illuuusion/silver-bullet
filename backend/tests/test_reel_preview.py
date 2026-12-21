"""Exercise real bounded FFmpeg on generated, non-user media."""

from pathlib import Path
from shutil import which

import pytest

from app.infrastructure.ffmpeg_media_intelligence import MediaInspectionError, run_media_command
from app.infrastructure.reel_preview import FfmpegReelPreview


@pytest.mark.asyncio
async def test_preview_from_local_video_is_small_jpeg(tmp_path: Path) -> None:
    if not which("ffmpeg"):
        pytest.skip("FFmpeg unavailable")
    video = tmp_path / "fixture.mp4"
    await run_media_command(
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=180x320:d=0.2",
        "-threads",
        "1",
        str(video),
        timeout_seconds=10,
    )
    preview = await FfmpegReelPreview().create(video)
    try:
        assert preview.path.read_bytes().startswith(b"\xff\xd8\xff")
        assert 0 < preview.byte_size <= 1_048_576
        assert preview.content_type == "image/jpeg"
    finally:
        preview.path.unlink()


@pytest.mark.asyncio
async def test_invalid_video_fails_without_leaving_temporary_preview(tmp_path: Path) -> None:
    if not which("ffmpeg"):
        pytest.skip("FFmpeg unavailable")
    source = tmp_path / "invalid"
    source.write_bytes(b"invalid media")
    with pytest.raises(MediaInspectionError):
        await FfmpegReelPreview().create(source)
