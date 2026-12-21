"""Networkless, credential-free decoder service. Only file bytes cross its UDS."""

import asyncio
import base64
import json
import os
import re
import resource
import signal
import struct
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.infrastructure.media_decoder_client import MAX_REQUEST, MAX_RESPONSE
from app.infrastructure.media_formats import MAX_MEDIA_BYTES, media_format, restricted_media_command

SOCKET = "/run/media-decoder/decoder.sock"
ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "HOME": "/tmp",
    "OMP_THREAD_LIMIT": "2",
    "OPENBLAS_NUM_THREADS": "2",
}
TOOLS = {
    "ffmpeg": "/usr/bin/ffmpeg",
    "ffprobe": "/usr/bin/ffprobe",
    "tesseract": "/usr/bin/tesseract",
    "whisper-cli": "/usr/local/bin/whisper-cli",
}
OUTPUTS = {"output.jpg", "output.png", "output.wav", "speech.json"}


class DecoderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tool: str
    args: list[str] = Field(min_length=1, max_length=100)
    files: dict[str, str] = Field(max_length=2)


def process_limits() -> None:
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (120, 121))
    resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024, 16 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    resource.setrlimit(resource.RLIMIT_AS, (2 * 1024 * 1024 * 1024, 2 * 1024 * 1024 * 1024))


def command_for(request: dict[str, Any], directory: Path) -> tuple[str, ...]:
    model = DecoderRequest.model_validate(request)
    if model.tool not in TOOLS:
        raise ValueError("invalid decoder request")
    args, files = model.args, model.files
    total = 0
    paths: dict[str, str] = {}
    for name, encoded in files.items():
        if re.fullmatch(r"input[0-9]{1,2}", name) is None:
            raise ValueError("invalid input")
        data = base64.b64decode(encoded, validate=True)
        total += len(data)
        if not 0 < total <= MAX_MEDIA_BYTES:
            raise ValueError("media input budget")
        source = directory / name
        source.write_bytes(data)
        mime, _ = media_format(source)
        if model.tool == "tesseract" and mime not in {"image/jpeg", "image/png", "image/webp"}:
            raise ValueError("invalid OCR input")
        if model.tool == "whisper-cli" and mime != "audio/wav":
            raise ValueError("invalid speech input")
        paths["@input/" + name] = str(source)
    result: list[str] = []
    for arg in args:
        if len(arg) > 2048 or "\x00" in arg:
            raise ValueError("invalid decoder argument")
        if arg in paths:
            arg = paths[arg]
        elif arg.startswith("@output/"):
            name = arg.removeprefix("@output/")
            if name not in OUTPUTS | {"speech"}:
                raise ValueError("invalid output")
            arg = str(directory / name)
        elif arg.startswith("/"):
            if arg not in {
                "/opt/studio-assets/tessdata",
                "/opt/studio-assets/ggml-small.bin",
                "/opt/studio-assets/ggml-tiny.en.bin",
            }:
                raise ValueError("invalid decoder path")
        elif "@" in arg or "://" in arg or "file:" in arg or ".." in arg:
            raise ValueError("invalid decoder argument")
        result.append(arg)
    return restricted_media_command((TOOLS[model.tool], *result))


async def bounded_output(stream: asyncio.StreamReader | None) -> bytes:
    assert stream is not None
    data = bytearray()
    while chunk := await stream.read(65536):
        data.extend(chunk)
        if len(data) > 1_000_000:
            raise ValueError("decoder diagnostic budget")
    return bytes(data)


async def execute(request: dict[str, Any], reader: asyncio.StreamReader) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="decode-", dir="/tmp") as temporary:
        directory = Path(temporary)
        command = command_for(request, directory)
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=directory,
            env=ENV,
            start_new_session=True,
            preexec_fn=process_limits,
        )
        work = asyncio.gather(
            bounded_output(process.stdout), bounded_output(process.stderr), process.wait()
        )
        disconnected = asyncio.create_task(reader.read(1))
        try:
            done, _ = await asyncio.wait(
                {work, disconnected}, timeout=330, return_when=asyncio.FIRST_COMPLETED
            )
            if work not in done or disconnected in done:
                raise TimeoutError("decoder canceled or timed out")
            stdout, stderr, code = await work
            outputs: dict[str, str] = {}
            total = 0
            for file in directory.iterdir():
                if file.name not in OUTPUTS:
                    continue
                if not file.is_file() or file.is_symlink():
                    raise ValueError("invalid decoder output")
                total += file.stat().st_size
                if total > 16 * 1024 * 1024:
                    raise ValueError("decoder output budget")
                outputs[file.name] = base64.b64encode(file.read_bytes()).decode("ascii")
            return {
                "code": code,
                "stdout": base64.b64encode(stdout).decode("ascii"),
                "stderr": base64.b64encode(stderr).decode("ascii"),
                "files": outputs,
            }
        finally:
            # Kill the process group even if the leader exited but left children.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
            disconnected.cancel()
            work.cancel()
            await asyncio.gather(work, disconnected, return_exceptions=True)


async def serve(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, lock: asyncio.Semaphore
) -> None:
    try:
        async with asyncio.timeout(350), lock:
            async with asyncio.timeout(15):
                size = struct.unpack("!I", await reader.readexactly(4))[0]
                if not 0 < size <= MAX_REQUEST:
                    raise ValueError("decoder request budget")
                request = json.loads(await reader.readexactly(size))
            response = await execute(request, reader)
            raw = json.dumps(response, separators=(",", ":")).encode()
            if len(raw) > MAX_RESPONSE:
                raise ValueError("decoder response budget")
            writer.write(struct.pack("!I", len(raw)) + raw)
            await writer.drain()
    except Exception:
        # Deliberately no request, media, paths or native diagnostics in logs.
        pass
    finally:
        writer.close()
        await writer.wait_closed()


async def main() -> None:
    os.umask(0o077)
    Path(SOCKET).unlink(missing_ok=True)
    lock = asyncio.Semaphore(1)
    server = await asyncio.start_unix_server(lambda r, w: serve(r, w, lock), path=SOCKET, backlog=4)
    os.chmod(SOCKET, 0o600)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
