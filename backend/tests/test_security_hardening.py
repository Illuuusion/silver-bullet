"""Harmless synthetic media and mounted restricted-boundary regressions."""

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from app.api import pilot
from app.api.oauth_requests import SAFE_OAUTH_ERRORS
from app.infrastructure.ffmpeg_media_intelligence import MediaInspectionError
from app.infrastructure.media_decoder import command_for
from app.infrastructure.media_execution import media_process_command, media_process_environment
from app.infrastructure.media_formats import (
    UnsupportedMedia,
    media_format,
    restricted_media_command,
)
from app.infrastructure.reel_preview import FfmpegReelPreview
from test_real_user_pilot import real_settings

SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1">'
    b'<rect width="1" height="1" fill="blue"/></svg>'
)
MP4_HEADER = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp42"


@pytest.mark.parametrize("name", ["cover.jpg", "video.mp4", "without-extension", "image.PNG"])
@pytest.mark.parametrize("mime", [None, "image/jpeg", "image/png", "video/mp4", "image/svg+xml"])
@pytest.mark.asyncio
async def test_svg_never_reaches_preview_or_decoder(tmp_path: Path, name: str, mime: str | None):
    source = tmp_path / name
    source.write_bytes(SVG)
    with pytest.raises(UnsupportedMedia):
        media_format(source, mime)
    with pytest.raises(MediaInspectionError):
        await FfmpegReelPreview().create(source)
    with pytest.raises(UnsupportedMedia):
        restricted_media_command(("ffmpeg", "-i", str(source), "-f", "null", "-"))


def test_content_not_filename_selects_demuxer_and_mime(tmp_path: Path):
    source = tmp_path / "renamed.svg"
    source.write_bytes(MP4_HEADER)
    assert media_format(source, "video/mp4") == ("video/mp4", "mov")
    with pytest.raises(UnsupportedMedia, match="mismatch"):
        media_format(source, "image/jpeg")
    command = restricted_media_command(("ffprobe", "-of", "json", str(source)))
    assert command[command.index("-f") + 1] == "mov"
    assert "svg" not in command[command.index("-codec_whitelist") + 1].split(",")


def test_size_and_png_pixel_budgets(tmp_path: Path):
    source = tmp_path / "large"
    with source.open("wb") as stream:
        stream.truncate(101 * 1024 * 1024)
    with pytest.raises(UnsupportedMedia, match="size"):
        media_format(source)
    source.write_bytes(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + (100000).to_bytes(4) * 2)
    with pytest.raises(UnsupportedMedia, match="pixel"):
        media_format(source)


@pytest.mark.parametrize(
    "tool,args",
    [
        ("sh", ["-c", "true"]),
        ("ffmpeg", ["-i", "/run/pilot-secrets/key"]),
        ("ffprobe", ["http://example.invalid/video"]),
        ("tesseract", ["@output/../../private", "stdout"]),
    ],
)
def test_decoder_rejects_non_file_authority(tmp_path: Path, tool: str, args: list[str]):
    with pytest.raises((ValueError, OSError)):
        command_for({"tool": tool, "args": args, "files": {}}, tmp_path)


def test_native_environment_has_no_credentials(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_INSTAGRAM_APP_SECRET", "synthetic-secret")
    monkeypatch.setenv("APP_TOKEN_VAULT_MASTER_KEY", "synthetic-vault")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "synthetic-storage")
    monkeypatch.setenv("SB_MEDIA_DECODER_SOCKET", "/run/media-decoder/decoder.sock")
    env = media_process_environment()
    assert not any("synthetic" in value for value in env.values())
    assert media_process_command("ffmpeg", "-version")[1:3] == (
        "-m",
        "app.infrastructure.media_decoder_client",
    )


def test_pause_only_exact_post_is_allowed():
    path = "/api/v1/social-accounts/instagram/10000000-0000-0000-0000-000000000001/import-pause"
    assert pilot.real_pilot_route("POST", path)
    for method in ("GET", "PUT", "DELETE", "PATCH"):
        assert not pilot.real_pilot_route(method, path)
    for suffix in ("/", "/anything", "-all"):
        assert not pilot.real_pilot_route("POST", path + suffix)
    assert not pilot.pilot_route("POST", path)


@pytest.mark.parametrize(
    "code", sorted(SAFE_OAUTH_ERRORS) + ["private-token", "unknown", "x" * 5000]
)
@pytest.mark.asyncio
async def test_mounted_middleware_preserves_only_safe_oauth_errors(
    monkeypatch: pytest.MonkeyPatch,
    code: str,
):
    monkeypatch.setattr(pilot, "get_settings", real_settings)

    class Limits:
        def __init__(self, *args: object):
            pass

        async def allow(self, *args: object):
            return True

    monkeypatch.setattr(pilot, "PilotLimits", Limits)

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        await JSONResponse({"detail": code, "private": "synthetic-hidden"}, 502)(
            scope, receive, send
        )

    async with AsyncClient(
        transport=ASGITransport(
            app=pilot.PilotBoundaryMiddleware(downstream), client=("127.0.0.1", 10)
        ),
        base_url="https://pilot.example.invalid",
    ) as client:
        response = await client.post(
            "/api/v1/social-connections/instagram/complete",
            headers={"Origin": "https://pilot.example.invalid"},
            json={},
        )
    assert response.status_code == 502
    assert response.json() == {
        "detail": code if code in SAFE_OAUTH_ERRORS else "Request unavailable"
    }
    assert response.headers["cache-control"] == "private, no-store"
