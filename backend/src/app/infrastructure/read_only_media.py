"""Offline image snapshot: no object-store client, URLs, decoder or cache writes."""

import asyncio
import os
import stat
from hashlib import sha256
from pathlib import Path

from app.content.media_measurements import MaterializedStoredObject


class LocalImageSnapshot:
    """Only read regular image files named by the hash of their canonical key."""

    def __init__(self, root: Path | None) -> None:
        self.root = root

    async def download_to_file(
        self, storage_key: str, destination: Path, *, max_bytes: int
    ) -> MaterializedStoredObject:
        return await asyncio.to_thread(self._read, storage_key, destination, max_bytes)

    def _read(
        self, storage_key: str, destination: Path, max_bytes: int
    ) -> MaterializedStoredObject:
        if self.root is None:
            raise FileNotFoundError("Local image snapshot unavailable")
        root = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            descriptor = os.open(
                sha256(storage_key.encode()).hexdigest(),
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=root,
            )
        finally:
            os.close(root)
        with os.fdopen(descriptor, "rb") as source:
            metadata = os.fstat(source.fileno())
            if not stat.S_ISREG(metadata.st_mode) or not 0 < metadata.st_size <= min(
                max_bytes, 1_048_576
            ):
                raise ValueError("Invalid local image size or type")
            data = source.read(min(max_bytes, 1_048_576) + 1)
        if len(data) != metadata.st_size or not (
            data.startswith(b"\xff\xd8\xff")
            or data.startswith(b"\x89PNG\r\n\x1a\n")
            or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
        ):
            raise ValueError("Invalid local image")
        destination.write_bytes(data)
        return MaterializedStoredObject(byte_size=len(data), sha256=sha256(data).hexdigest())
