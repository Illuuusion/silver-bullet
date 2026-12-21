"""Bounded file-only Unix RPC; no worker environment crosses the decoder boundary."""

import base64
import json
import os
import socket
import struct
import sys
from pathlib import Path
from typing import Any

from app.infrastructure.media_formats import MAX_MEDIA_BYTES

MAX_REQUEST = 141 * 1024 * 1024
MAX_RESPONSE = 24 * 1024 * 1024


def receive(stream: socket.socket, count: int) -> bytes:
    result = bytearray()
    while len(result) < count:
        chunk = stream.recv(min(65536, count - len(result)))
        if not chunk:
            raise OSError("decoder disconnected")
        result.extend(chunk)
    return bytes(result)


def prepare(command: list[str]) -> tuple[dict[str, Any], dict[str, Path]]:
    tool, *args = command
    tool = Path(tool).name
    if tool not in {"ffmpeg", "ffprobe", "tesseract", "whisper-cli"}:
        raise ValueError("unsupported decoder")
    inputs: dict[int, str] = {}
    outputs: dict[str, Path] = {}
    if tool in {"ffmpeg", "ffprobe"}:
        for i, arg in enumerate(args):
            if arg == "-i":
                inputs[i + 1] = "media"
        if tool == "ffprobe" and not inputs and args and args[-1] not in {"-version", "--version"}:
            inputs[len(args) - 1] = "media"
        if tool == "ffmpeg" and args[-1] not in {"-", "-version", "--version"}:
            outputs["output" + Path(args[-1]).suffix] = Path(args[-1])
            args[-1] = "@output/" + next(iter(outputs))
    elif tool == "tesseract":
        if args[0] not in {"--version", "--list-langs", "--tessdata-dir"}:
            inputs[0] = "image"
        if "--tessdata-dir" in args:
            args[args.index("--tessdata-dir") + 1] = "/opt/studio-assets/tessdata"
    else:
        inputs[args.index("-f") + 1] = "audio"
        model_index = args.index("-m") + 1
        if Path(args[model_index]).name not in {"ggml-small.bin", "ggml-tiny.en.bin"}:
            raise ValueError("unsupported speech model")
        args[model_index] = "/opt/studio-assets/" + Path(args[model_index]).name
        output_index = args.index("-of") + 1
        outputs["speech.json"] = Path(args[output_index]).with_suffix(".json")
        args[output_index] = "@output/speech"
    files: dict[str, str] = {}
    total = 0
    for index in inputs:
        source = Path(args[index])
        size = source.stat().st_size
        total += size
        if not source.is_file() or not 0 < size <= MAX_MEDIA_BYTES or total > MAX_MEDIA_BYTES:
            raise ValueError("media input budget")
        name = f"input{index}"
        files[name] = base64.b64encode(source.read_bytes()).decode("ascii")
        args[index] = "@input/" + name
    return {"tool": tool, "args": args, "files": files}, outputs


def main() -> int:
    request, outputs = prepare(sys.argv[1:])
    raw = json.dumps(request, separators=(",", ":")).encode()
    if len(raw) > MAX_REQUEST:
        raise ValueError("decoder request budget")
    with socket.socket(socket.AF_UNIX) as stream:
        stream.settimeout(340)
        stream.connect(os.environ["SB_MEDIA_DECODER_SOCKET"])
        stream.sendall(struct.pack("!I", len(raw)) + raw)
        size = struct.unpack("!I", receive(stream, 4))[0]
        if size > MAX_RESPONSE:
            raise ValueError("decoder response budget")
        result = json.loads(receive(stream, size))
    if set(result) != {"code", "stdout", "stderr", "files"}:
        raise ValueError("invalid decoder response")
    total = 0
    for name, encoded in result["files"].items():
        if name not in outputs or outputs[name].is_symlink():
            raise ValueError("unexpected decoder output")
        data = base64.b64decode(encoded, validate=True)
        total += len(data)
        if total > 16 * 1024 * 1024:
            raise ValueError("decoder output budget")
        outputs[name].write_bytes(data)
    sys.stdout.buffer.write(base64.b64decode(result["stdout"], validate=True))
    sys.stderr.buffer.write(base64.b64decode(result["stderr"], validate=True))
    return int(result["code"])


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        # No paths, media, provider payloads or exception diagnostics in worker logs.
        sys.stderr.write("media decoder unavailable or input rejected\n")
        sys.exit(1)
