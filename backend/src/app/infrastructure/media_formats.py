"""Small content signature allowlist before invoking any native media parser.

This is an admission check, not a claim that an admitted file is well formed.
Native parsing still belongs in the restricted decoder runtime.
"""

from pathlib import Path

MAX_MEDIA_BYTES = 100 * 1024 * 1024


class UnsupportedMedia(ValueError):
    pass


def media_format(path: Path, content_type: str | None = None) -> tuple[str, str]:
    size = path.stat().st_size
    if not 0 < size <= MAX_MEDIA_BYTES:
        raise UnsupportedMedia("media_size_limit")
    with path.open("rb") as source:
        header = source.read(64)
    if header.startswith(b"\xff\xd8\xff"):
        mime, demuxer = "image/jpeg", "jpeg_pipe"
    elif header.startswith(b"\x89PNG\r\n\x1a\n"):
        mime, demuxer = "image/png", "png_pipe"
        if len(header) < 24 or header[12:16] != b"IHDR":
            raise UnsupportedMedia("invalid_png_header")
        width, height = int.from_bytes(header[16:20]), int.from_bytes(header[20:24])
        if not 0 < width * height <= 16_777_216 or not width or not height:
            raise UnsupportedMedia("media_pixel_limit")
    elif header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        mime, demuxer = "image/webp", "webp_pipe"
    elif header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        mime, demuxer = "audio/wav", "wav"
    elif (
        len(header) >= 16
        and header[4:8] == b"ftyp"
        and header[8:12]
        in {
            b"isom",
            b"iso2",
            b"mp41",
            b"mp42",
            b"avc1",
            b"M4V ",
            b"qt  ",
            b"dash",
        }
        and 16 <= int.from_bytes(header[:4]) <= size
    ):
        mime, demuxer = "video/mp4", "mov"
    else:
        # SVG/XML, playlists, archives, image sequences and unknown formats are
        # deliberately absent, independent of extension or declared MIME.
        raise UnsupportedMedia("unsupported_media_format")
    aliases = {
        "video/quicktime": "video/mp4",
        "audio/x-wav": "audio/wav",
        "image/jpg": "image/jpeg",
    }
    if content_type is not None and aliases.get(content_type, content_type) != mime:
        raise UnsupportedMedia("media_content_type_mismatch")
    return mime, demuxer


def restricted_media_command(command: tuple[str, ...]) -> tuple[str, ...]:
    """Force a known input demuxer and small decoder set, never auto-detect SVG."""
    tool, *arguments = command
    if Path(tool).name not in {"ffmpeg", "ffprobe"}:
        return command
    if arguments in (["-version"], ["--version"]):
        return command
    inputs = [i + 1 for i, arg in enumerate(arguments) if arg == "-i"]
    if not inputs and Path(tool).name == "ffprobe" and arguments:
        inputs = [len(arguments) - 1]
    for index in reversed(inputs):
        value = arguments[index]
        # lavfi is used only to create synthetic fixtures, never by acquisition.
        if index >= 3 and arguments[index - 3 : index - 1] == ["-f", "lavfi"]:
            continue
        _, demuxer = media_format(Path(value))
        position = index - 1 if arguments[index - 1] == "-i" else index
        arguments[position:position] = [
            "-f",
            demuxer,
            "-protocol_whitelist",
            "file,pipe",
            "-codec_whitelist",
            "h264,hevc,av1,vp9,mpeg4,mjpeg,png,webp,aac,mp3,opus,pcm_s16le,pcm_s24le,pcm_f32le",
            "-max_pixels",
            "16777216",
            "-max_alloc",
            "67108864",
            "-threads",
            "2",
        ]
    if Path(tool).name == "ffmpeg" and inputs:
        bounds = ["-t", "180"]
        if "-frames:v" not in arguments:
            bounds += ["-frames:v", "10800"]
        arguments[-1:-1] = bounds
    return (tool, *arguments)
