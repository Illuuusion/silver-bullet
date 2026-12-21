"""Offline deletion obligations kept separately from database backups.

The operator must preserve the CURRENT ledger, its dataset UUID and private custody.
This is not tamper-proof storage and cannot detect operator rollback to an old copy.
"""

import fcntl
import json
import os
import stat
from pathlib import Path
from types import TracebackType
from typing import Any
from uuid import UUID

from app.identity.security import aware_now
from app.infrastructure.persistence.pilot_access import valid_handle
from app.infrastructure.persistence.pilot_privacy import PilotPrivacy


class DeletionLedger:
    """Locked, private JSONL; fsync obligation before committing database erasure."""

    def __init__(self, path: Path, dataset: UUID) -> None:
        self.path, self.dataset = path, str(dataset)
        self.fd = -1
        self.records: list[dict[str, Any]] = []

    @staticmethod
    def create(path: Path, dataset: UUID) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, (json.dumps({"schema": 1, "dataset": str(dataset)}) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def __enter__(self) -> "DeletionLedger":
        self.fd = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            info = os.fstat(self.fd)
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError("Private regular 0600 ledger required")
            if info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size > 1024 * 1024:
                raise ValueError("Unsafe ledger ownership, links or size")
            data = os.read(self.fd, 1024 * 1024 + 1).decode()
            if not data.endswith("\n"):
                raise ValueError("Incomplete ledger")
            lines = [json.loads(line) for line in data.splitlines()]
            if not lines or lines[0] != {"schema": 1, "dataset": self.dataset}:
                raise ValueError("Wrong ledger dataset")
            for record in lines[1:]:
                if set(record) != {"user", "handle", "at"}:
                    raise ValueError("Malformed obligation")
                UUID(record["user"])
                if not valid_handle(record["handle"]) or not isinstance(record["at"], str):
                    raise ValueError("Malformed obligation")
            self.records = lines[1:]
            return self
        except BaseException:
            os.close(self.fd)
            self.fd = -1
            raise

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        os.close(self.fd)
        self.fd = -1

    async def delete(self, privacy: PilotPrivacy, handle: str, user: UUID) -> int:
        # Scope validation happens before recording, and deletion revalidates under locks.
        await privacy.export(handle, user)
        record = {"user": str(user), "handle": handle, "at": aware_now().isoformat()}
        payload = (json.dumps(record) + "\n").encode()
        if os.write(self.fd, payload) != len(payload):
            raise OSError("Incomplete obligation; keep runtime offline")
        os.fsync(self.fd)
        self.records.append(record)
        return await privacy.delete(handle, user)

    async def reconcile(self, privacy: PilotPrivacy) -> None:
        for record in self.records:
            await privacy.reconcile_deleted(record["handle"], UUID(record["user"]))
        # Restore is quarantined: ALL previous sessions and admissions lose access,
        # including disables that happened after backup. Other drafts remain intact.
        await privacy.quarantine_restored_access()
