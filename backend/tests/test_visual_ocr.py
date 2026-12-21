"""Deterministic timestamps and real local FFmpeg/Tesseract observations."""

import asyncio
import errno
import hashlib
import os
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from temporalio.exceptions import ApplicationError

from app.content.media_measurements import (
    MaterializedStoredObject,
    StoredMediaAssetMetadata,
    VideoMeasurementTransientError,
)
from app.content.visual_ocr import (
    ObserveStoredVideoText,
    VisualOcrConfigurationError,
    VisualOcrOutputError,
    VisualOcrResultV1,
    VisualOcrTransientError,
    normalize_ocr_text,
    sample_timestamps,
)
from app.infrastructure.video_probe import FfprobeVideoProbe
from app.infrastructure.visual_ocr import FfmpegPngFrameExtractor, TesseractOpticalTextRecognizer
from app.workflows.visual_ocr import VisualOcrWorkflowInput
from app.workflows.visual_ocr_activities import VisualOcrActivities


def test_sampling_boundaries() -> None:
    assert sample_timestamps(Decimal("0.04")) == (Decimal("0.020"),)
    assert sample_timestamps(Decimal("8")) == (Decimal("0.100"), Decimal("7.900"))
    assert sample_timestamps(Decimal("8.2")) == (Decimal("0.100"), Decimal("8.100"))
    assert sample_timestamps(Decimal("180")) == tuple(
        Decimal("0.100") + Decimal(8) * index for index in range(23)
    )
    assert len(sample_timestamps(Decimal("180"))) <= 30
    assert sample_timestamps(Decimal("0.2")) == (Decimal("0.100"),)
    assert sample_timestamps(Decimal("0.0001")) == (Decimal("0.00005"),)


def test_text_normalization_preserves_lines_and_spelling() -> None:
    assert normalize_ocr_text("  HELLO  WORLD\r\nF1RST\r\n ") == "HELLO  WORLD\nF1RST"


@pytest.mark.asyncio
async def test_malformed_ocr_encoding_is_not_empty_text(tmp_path: Path) -> None:
    executable = tmp_path / "bad-ocr"
    executable.write_text("#!/bin/sh\nprintf '\\377'\n")
    executable.chmod(0o700)
    with pytest.raises(VisualOcrOutputError, match="encoding"):
        await TesseractOpticalTextRecognizer(executable=str(executable)).recognize(
            tmp_path / "frame.png"
        )


@pytest.mark.asyncio
async def test_missing_language_is_permanent_configuration_error(tmp_path: Path) -> None:
    executable = tmp_path / "no-eng"
    executable.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = '--version' ]; then printf 'tesseract 5.5.3\\n'; exit 0; fi\n"
        "if [ \"$1\" = '--list-langs' ]; then printf 'osd\\n'; exit 0; fi\n"
        "exit 1\n"
    )
    executable.chmod(0o700)
    with pytest.raises(VisualOcrConfigurationError, match="English language data"):
        await TesseractOpticalTextRecognizer(executable=str(executable)).validate()


@pytest.mark.asyncio
async def test_wrong_version_is_permanent_configuration_error(tmp_path: Path) -> None:
    executable = tmp_path / "wrong-version"
    executable.write_text("#!/bin/sh\nprintf 'tesseract 4.0.0\\n'\n")
    executable.chmod(0o700)
    with pytest.raises(VisualOcrConfigurationError, match="runtime version"):
        await TesseractOpticalTextRecognizer(executable=str(executable)).validate()


@pytest.mark.asyncio
async def test_dev_null_executable_is_permanent_configuration_error() -> None:
    if os.name != "posix":
        pytest.skip("POSIX executable path semantics are required")
    with pytest.raises(VisualOcrConfigurationError, match="executable") as raised:
        await TesseractOpticalTextRecognizer(executable="/dev/null").validate()
    assert isinstance(raised.value.__cause__, OSError)
    assert raised.value.__cause__.errno in {errno.EACCES, errno.ENOEXEC}


@pytest.mark.asyncio
async def test_missing_executable_is_permanent_configuration_error(tmp_path: Path) -> None:
    with pytest.raises(VisualOcrConfigurationError, match="executable") as raised:
        await TesseractOpticalTextRecognizer(
            executable=str(tmp_path / "missing-tesseract")
        ).validate()
    assert isinstance(raised.value.__cause__, OSError)
    assert raised.value.__cause__.errno == errno.ENOENT


@pytest.mark.asyncio
async def test_permission_denied_executable_is_permanent(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX execute permissions are required")
    executable = tmp_path / "no-execute"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o600)
    with pytest.raises(VisualOcrConfigurationError, match="executable") as raised:
        await TesseractOpticalTextRecognizer(executable=str(executable)).validate()
    assert isinstance(raised.value.__cause__, OSError)
    assert raised.value.__cause__.errno == errno.EACCES


@pytest.mark.asyncio
async def test_invalid_executable_format_is_permanent(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX executable format semantics are required")
    executable = tmp_path / "invalid-format"
    executable.write_bytes(b"not an executable format\n")
    executable.chmod(0o700)
    with pytest.raises(VisualOcrConfigurationError, match="executable") as raised:
        await TesseractOpticalTextRecognizer(executable=str(executable)).validate()
    assert isinstance(raised.value.__cause__, OSError)
    assert raised.value.__cause__.errno == errno.ENOEXEC


@pytest.mark.asyncio
async def test_nondirectory_executable_path_is_permanent(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX path component semantics are required")
    component = tmp_path / "regular-file"
    component.write_text("not a directory")
    with pytest.raises(VisualOcrConfigurationError, match="executable") as raised:
        await TesseractOpticalTextRecognizer(executable=str(component / "tesseract")).validate()
    assert isinstance(raised.value.__cause__, OSError)
    assert raised.value.__cause__.errno == errno.ENOTDIR


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["validate", "recognize"])
@pytest.mark.parametrize("resource_errno", [errno.EAGAIN, errno.ENOMEM, errno.EMFILE, errno.ENFILE])
async def test_resource_launch_error_is_retryable(
    monkeypatch: pytest.MonkeyPatch, operation: str, resource_errno: int
) -> None:
    async def fail_launch(*_args: object, **_kwargs: object) -> None:
        raise OSError(resource_errno, "injected resource error")

    monkeypatch.setattr("app.infrastructure.visual_ocr.asyncio.create_subprocess_exec", fail_launch)
    recognizer = TesseractOpticalTextRecognizer()
    with pytest.raises(VisualOcrTransientError, match="could not be started"):
        if operation == "validate":
            await recognizer.validate()
        else:
            await recognizer.recognize(Path("unused.png"))


@pytest.mark.asyncio
async def test_unknown_launch_oserror_is_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_launch(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.EIO, "injected unknown error")

    monkeypatch.setattr("app.infrastructure.visual_ocr.asyncio.create_subprocess_exec", fail_launch)
    with pytest.raises(VisualOcrTransientError, match="could not be started"):
        await TesseractOpticalTextRecognizer().validate()


@pytest.mark.asyncio
@pytest.mark.parametrize("launch_errno", [errno.ELOOP, errno.ENAMETOOLONG])
async def test_other_deterministic_path_errors_are_permanent(
    monkeypatch: pytest.MonkeyPatch, launch_errno: int
) -> None:
    async def fail_launch(*_args: object, **_kwargs: object) -> None:
        raise OSError(launch_errno, "injected path error")

    monkeypatch.setattr("app.infrastructure.visual_ocr.asyncio.create_subprocess_exec", fail_launch)
    with pytest.raises(VisualOcrConfigurationError, match="executable"):
        await TesseractOpticalTextRecognizer().validate()


@pytest.mark.asyncio
async def test_recognition_launch_path_error_is_permanent(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX execute permissions are required")
    executable = tmp_path / "no-execute"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o600)
    with pytest.raises(VisualOcrConfigurationError, match="executable"):
        await TesseractOpticalTextRecognizer(executable=str(executable)).recognize(
            tmp_path / "frame.png"
        )


@pytest.mark.asyncio
async def test_activity_maps_permanent_launch_error_non_retryably(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_launch(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.EACCES, "injected path error")

    monkeypatch.setattr("app.infrastructure.visual_ocr.asyncio.create_subprocess_exec", fail_launch)

    class FailingService(ObserveStoredVideoText):
        def __init__(self) -> None:
            pass

        async def execute(self, asset_id: UUID) -> VisualOcrResultV1:
            _ = asset_id
            await TesseractOpticalTextRecognizer().validate()
            raise AssertionError("validation should fail before recognition")

    activities = VisualOcrActivities(FailingService())
    with pytest.raises(ApplicationError) as raised:
        await activities.observe_stored_video_text(VisualOcrWorkflowInput(asset_id=uuid4()))
    assert raised.value.non_retryable
    assert raised.value.type == "VisualOcrConfigurationError"


@pytest.mark.asyncio
async def test_activity_leaves_resource_launch_error_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_launch(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.EAGAIN, "injected resource error")

    monkeypatch.setattr("app.infrastructure.visual_ocr.asyncio.create_subprocess_exec", fail_launch)

    class FailingService(ObserveStoredVideoText):
        def __init__(self) -> None:
            pass

        async def execute(self, asset_id: UUID) -> VisualOcrResultV1:
            _ = asset_id
            await TesseractOpticalTextRecognizer().validate()
            raise AssertionError("validation should fail before recognition")

    activities = VisualOcrActivities(FailingService())
    with pytest.raises(VisualOcrTransientError, match="could not be started"):
        await activities.observe_stored_video_text(VisualOcrWorkflowInput(asset_id=uuid4()))


@pytest.mark.asyncio
async def test_generic_recognition_nonzero_exit_is_retryable(tmp_path: Path) -> None:
    executable = tmp_path / "failed-ocr"
    executable.write_text("#!/bin/sh\nexit 17\n")
    executable.chmod(0o700)
    with pytest.raises(VisualOcrTransientError, match="OCR process failed"):
        await TesseractOpticalTextRecognizer(executable=str(executable)).recognize(
            tmp_path / "frame.png"
        )


@pytest.mark.asyncio
async def test_signal_terminated_recognition_is_retryable(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX signal return codes are required")
    executable = tmp_path / "signalled-ocr"
    executable.write_text("#!/bin/sh\nkill -TERM $$\n")
    executable.chmod(0o700)
    process = await asyncio.create_subprocess_exec(str(executable))
    await process.wait()
    assert process.returncode is not None and process.returncode < 0
    with pytest.raises(VisualOcrTransientError, match="OCR process failed"):
        await TesseractOpticalTextRecognizer(executable=str(executable)).recognize(
            tmp_path / "frame.png"
        )


def _slow_executable(path: Path, pid_path: Path) -> None:
    path.write_text(f"#!/bin/sh\nprintf '%s' \"$$\" > '{pid_path}'\nexec sleep 30\n")
    path.chmod(0o700)


@pytest.mark.asyncio
async def test_ocr_timeout_reaps_child(tmp_path: Path) -> None:
    executable, pid_path = tmp_path / "slow-ocr", tmp_path / "ocr.pid"
    _slow_executable(executable, pid_path)
    with pytest.raises(VisualOcrTransientError, match="timed out"):
        await TesseractOpticalTextRecognizer(
            executable=str(executable), timeout_seconds=0.5
        ).recognize(tmp_path / "frame.png")
    if pid_path.exists():
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_path.read_text()), 0)


@pytest.mark.asyncio
async def test_ocr_cancellation_reaps_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Match the FFmpeg cancellation test: fresh executables can take more than
    # one second to start on macOS. Cancel only after the real child is ready.
    executable = tmp_path / "slow-ocr.sh"
    executable.write_text("printf 'READY\\n'\nexec sleep 30\n")
    spawn = asyncio.create_subprocess_exec
    ready: asyncio.Future[asyncio.subprocess.Process] = asyncio.get_running_loop().create_future()

    async def create_process(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        assert args[0] == "tesseract"
        process = await spawn("/bin/sh", str(executable), *args[1:], **kwargs)
        try:
            assert process.stdout is not None
            assert await process.stdout.readline() == b"READY\n"
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise
        ready.set_result(process)
        return process

    monkeypatch.setattr(
        "app.infrastructure.visual_ocr.asyncio.create_subprocess_exec", create_process
    )
    task = asyncio.create_task(
        TesseractOpticalTextRecognizer().recognize(tmp_path / "frame.png")
    )
    try:
        process = await asyncio.wait_for(ready, timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert process.returncode is not None and process.returncode < 0
    with pytest.raises(ProcessLookupError):
        os.kill(process.pid, 0)


@pytest.mark.asyncio
async def test_ffmpeg_cancellation_reaps_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Use the system shell explicitly: executing a fresh PATH-shadow binary can
    # incur platform startup checks unrelated to FFmpeg cancellation. Readiness
    # comes from the actual child, rather than a one-second PID-file poll.
    executable = tmp_path / "slow-ffmpeg.sh"
    executable.write_text("printf 'READY\\n'\nexec sleep 30\n")
    spawn = asyncio.create_subprocess_exec
    ready: asyncio.Future[asyncio.subprocess.Process] = asyncio.get_running_loop().create_future()

    async def create_process(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        assert args[0] == "ffmpeg"
        process = await spawn("/bin/sh", str(executable), *args[1:], **kwargs)
        try:
            assert process.stdout is not None
            assert await process.stdout.readline() == b"READY\n"
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise
        ready.set_result(process)
        return process

    monkeypatch.setattr(
        "app.infrastructure.video_probe.asyncio.create_subprocess_exec", create_process
    )
    task = asyncio.create_task(
        FfmpegPngFrameExtractor(timeout_seconds=5).extract(
            tmp_path / "source", Decimal("0.1"), tmp_path / "frame.png"
        )
    )
    try:
        process = await asyncio.wait_for(ready, timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert process.returncode is not None and process.returncode < 0
    with pytest.raises(ProcessLookupError):
        os.kill(process.pid, 0)


@pytest.mark.asyncio
async def test_ffmpeg_timeout_reaps_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    executable, pid_path = tmp_path / "ffmpeg", tmp_path / "ffmpeg.pid"
    _slow_executable(executable, pid_path)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    with pytest.raises(VideoMeasurementTransientError, match="timed out"):
        await FfmpegPngFrameExtractor(timeout_seconds=0.5).extract(
            tmp_path / "source", Decimal("0.1"), tmp_path / "frame.png"
        )
    if pid_path.exists():
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_path.read_text()), 0)


@pytest.mark.asyncio
async def test_cancelled_observation_removes_source_and_partial_frame(tmp_path: Path) -> None:
    video = tmp_path / "source.mp4"
    make_fixture_video(video, (("HELLO WORLD", "1"),))
    started = asyncio.Event()
    proceed = asyncio.Event()
    paths: list[Path] = []

    class PartialExtractor:
        async def extract(self, source: Path, timestamp: Decimal, destination: Path) -> None:
            _ = timestamp
            destination.write_bytes(b"partial")
            paths.extend((source, destination))
            started.set()
            await proceed.wait()

    class UnusedRecognizer:
        async def validate(self) -> None:
            pass

        async def recognize(self, frame_path: Path) -> str:
            raise AssertionError("Cancellation must precede OCR")

    asset_id, content_id = uuid4(), uuid4()
    service = ObserveStoredVideoText(
        _Inspector(video, asset_id, content_id),
        _Materializer(video),
        FfprobeVideoProbe(),
        PartialExtractor(),
        UnusedRecognizer(),
        max_bytes=10_000_000,
    )
    task = asyncio.create_task(service.execute(asset_id))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(paths) == 2
    assert all(not path.exists() for path in paths)


GLYPHS = {
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "C": ("01111", "10000", "10000", "10000", "10000", "10000", "01111"),
    "D": ("11110", "10001", "10001", "10001", "10001", "10001", "11110"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "N": ("10001", "11001", "10101", "10101", "10011", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "R": ("11110", "10001", "10001", "11110", "10010", "10001", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "10101", "01010"),
    " ": ("00000",) * 7,
}


def _image(path: Path, label: str) -> None:
    width, height, scale = 800, 240, 12
    data = bytearray(b"\0" * (width * height * 3))
    x0 = (width - (len(label) * 6 - 1) * scale) // 2
    y0 = (height - 7 * scale) // 2
    for index, letter in enumerate(label):
        for row, bits in enumerate(GLYPHS[letter]):
            for column, bit in enumerate(bits):
                if bit == "1":
                    for dy in range(scale):
                        for dx in range(scale):
                            offset = (
                                (y0 + row * scale + dy) * width
                                + x0
                                + (index * 6 + column) * scale
                                + dx
                            ) * 3
                            data[offset : offset + 3] = b"\xff\xff\xff"
    path.write_bytes(f"P6\n{width} {height}\n255\n".encode() + data)


def make_fixture_video(path: Path, sections: tuple[tuple[str, str], ...]) -> None:
    clips: list[Path] = []
    for index, (label, duration) in enumerate(sections):
        image = path.parent / f"image-{index}.ppm"
        clip = path.parent / f"clip-{index}.mp4"
        _image(image, label)
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-loop",
                "1",
                "-framerate",
                "25",
                "-i",
                str(image),
                "-t",
                duration,
                "-pix_fmt",
                "yuv420p",
                "-c:v",
                "mpeg4",
                "-y",
                str(clip),
            ],
            check=True,
            timeout=30,
        )
        clips.append(clip)
    if len(clips) == 1:
        shutil.copyfile(clips[0], path)
    else:
        listing = path.parent / "clips.txt"
        listing.write_text("".join(f"file '{clip}'\n" for clip in clips))
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(listing),
                "-c",
                "copy",
                "-y",
                str(path),
            ],
            check=True,
            timeout=30,
        )


class _Inspector:
    def __init__(self, source: Path, asset_id: UUID, content_id: UUID) -> None:
        self.source = source
        self.asset_id = asset_id
        self.content_id = content_id

    async def inspect(self, asset_id: UUID) -> StoredMediaAssetMetadata:
        assert asset_id == self.asset_id
        content = self.source.read_bytes()
        return StoredMediaAssetMetadata(
            asset_id=asset_id,
            content_item_id=self.content_id,
            acquisition_state="stored",
            media_kind="video",
            storage_key="fixture",
            content_type="video/mp4",
            byte_size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            duration_seconds=None,
        )


class _Materializer:
    def __init__(self, source: Path) -> None:
        self.source = source

    async def download_to_file(
        self, storage_key: str, destination: Path, *, max_bytes: int
    ) -> MaterializedStoredObject:
        assert storage_key == "fixture"
        content = self.source.read_bytes()
        assert len(content) <= max_bytes
        destination.write_bytes(content)
        return MaterializedStoredObject(
            byte_size=len(content), sha256=hashlib.sha256(content).hexdigest()
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sections", "expected"),
    [
        ((("HELLO WORLD", "2"),), ("HELLO", "WORLD")),
        ((("", "2"),), ()),
        ((("FIRST", "4"), ("SECOND", "5")), ("FIRST", "SECOND")),
        ((("HELLO WORLD", "0.2"),), ("HELLO", "WORLD")),
    ],
)
async def test_real_ocr_video(
    tmp_path: Path, sections: tuple[tuple[str, str], ...], expected: tuple[str, ...]
) -> None:
    if not shutil.which("tesseract") or not shutil.which("ffmpeg"):
        pytest.skip("real Tesseract and FFmpeg are required")
    video = tmp_path / "video.mp4"
    make_fixture_video(video, sections)
    asset_id, content_id = uuid4(), uuid4()
    service = ObserveStoredVideoText(
        _Inspector(video, asset_id, content_id),
        _Materializer(video),
        FfprobeVideoProbe(),
        FfmpegPngFrameExtractor(),
        TesseractOpticalTextRecognizer(),
        max_bytes=10_000_000,
    )
    result = await service.execute(asset_id)
    assert result.status == "observed"
    assert tuple(frame.ordinal for frame in result.frames) == tuple(range(len(result.frames)))
    assert tuple(Decimal(frame.timestamp_seconds) for frame in result.frames) == tuple(
        sorted({Decimal(frame.timestamp_seconds) for frame in result.frames})
    )
    if not expected:
        assert all(frame.recognized_text == "" for frame in result.frames)
    elif len(sections) == 2:
        assert "FIRST" in result.frames[0].recognized_text
        assert "SECOND" in result.frames[-1].recognized_text
    else:
        assert all(word in result.frames[0].recognized_text for word in expected)


@pytest.mark.asyncio
async def test_real_audio_only_asset_returns_no_video(tmp_path: Path) -> None:
    video = tmp_path / "audio-only.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=mono",
            "-t",
            "1",
            "-c:a",
            "aac",
            "-y",
            str(video),
        ],
        check=True,
        timeout=30,
    )
    asset_id, content_id = uuid4(), uuid4()
    service = ObserveStoredVideoText(
        _Inspector(video, asset_id, content_id),
        _Materializer(video),
        FfprobeVideoProbe(),
        FfmpegPngFrameExtractor(),
        TesseractOpticalTextRecognizer(),
        max_bytes=10_000_000,
    )
    result = await service.execute(asset_id)
    assert result.status == "no_video"
    assert result.frames == ()
