"""Generate small deterministic local media fixtures for the development demo."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

DEMO_MEDIA_ROOT = Path(__file__).resolve().parents[3] / ".demo-media"
DEMO_MEDIA_PREFIX = "demo/feature-performance"


@dataclass(frozen=True)
class DemoMediaFixture:
    duration_seconds: int
    scene_count: int
    has_audio: bool


DEMO_MEDIA_FIXTURES: tuple[DemoMediaFixture, ...] = (
    DemoMediaFixture(8, 1, True),
    DemoMediaFixture(12, 2, False),
    DemoMediaFixture(16, 3, True),
    DemoMediaFixture(20, 4, False),
    DemoMediaFixture(24, 1, True),
    DemoMediaFixture(10, 2, False),
    DemoMediaFixture(14, 3, True),
    DemoMediaFixture(18, 4, False),
    DemoMediaFixture(22, 5, True),
)

_COLORS = ("black", "white", "red", "blue", "yellow")


def fixture_storage_key(index: int) -> str:
    _fixture(index)
    return f"{DEMO_MEDIA_PREFIX}/reel-{index + 1}.mp4"


def fixture_path(root: Path, index: int) -> Path:
    return root / fixture_storage_key(index)


def fixture_metadata(root: Path, index: int) -> tuple[str, int]:
    path = fixture_path(root, index)
    if not path.is_file():
        raise RuntimeError("Demo media fixtures are missing. Run `make demo-media` first.")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest, path.stat().st_size


def generate_demo_media(root: Path = DEMO_MEDIA_ROOT) -> tuple[Path, ...]:
    """Create missing synthetic MP4s without replacing existing demo fixtures."""

    if shutil.which("ffmpeg") is None:
        raise RuntimeError("FFmpeg is required to generate demo media fixtures.")
    paths: list[Path] = []
    for index, fixture in enumerate(DEMO_MEDIA_FIXTURES):
        path = fixture_path(root, index)
        paths.append(path)
        if path.is_file():
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        _generate_fixture(path, fixture, index)
    return tuple(paths)


def _generate_fixture(path: Path, fixture: DemoMediaFixture, index: int) -> None:
    segment_duration = fixture.duration_seconds / fixture.scene_count
    command = ["ffmpeg", "-y"]
    for scene_index in range(fixture.scene_count):
        color = _COLORS[(index + scene_index) % len(_COLORS)]
        command.extend(
            ("-f", "lavfi", "-i", f"color=c={color}:s=320x180:r=24:d={segment_duration}")
        )
    if fixture.has_audio:
        audio_source = (
            f"sine=frequency={330 + index * 30}:sample_rate=44100:"
            f"duration={fixture.duration_seconds}"
        )
        command.extend(
            (
                "-f",
                "lavfi",
                "-i",
                audio_source,
            )
        )
    video_inputs = "".join(f"[{scene_index}:v]" for scene_index in range(fixture.scene_count))
    command.extend(
        (
            "-filter_complex",
            f"{video_inputs}concat=n={fixture.scene_count}:v=1:a=0,format=yuv420p[video]",
            "-map",
            "[video]",
        )
    )
    if fixture.has_audio:
        command.extend(("-map", f"{fixture.scene_count}:a", "-c:a", "aac"))
    else:
        command.append("-an")
    command.extend(("-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path)))
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=90)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("Demo media fixture generation timed out.") from error
    except subprocess.CalledProcessError as error:
        raise RuntimeError("Demo media fixture generation failed.") from error


def _fixture(index: int) -> DemoMediaFixture:
    try:
        return DEMO_MEDIA_FIXTURES[index]
    except IndexError as error:
        raise ValueError(f"Unknown demo media fixture index: {index}") from error


def main() -> None:
    paths = generate_demo_media()
    print(f"Demo media ready: {len(paths)} fixtures under {DEMO_MEDIA_ROOT}")


if __name__ == "__main__":
    main()
