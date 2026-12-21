"""External durable obligation failure boundaries; no database or secrets needed."""

import json
from pathlib import Path
from uuid import uuid4

import pytest

from app.operations.pilot_deletion_ledger import DeletionLedger


def test_ledger_missing_wrong_dataset_permissions_and_partial_fail_closed(tmp_path: Path) -> None:
    path, dataset = tmp_path / "ledger.jsonl", uuid4()
    with pytest.raises(FileNotFoundError), DeletionLedger(path, dataset):
        pass
    DeletionLedger.create(path, dataset)
    with pytest.raises(FileExistsError):
        DeletionLedger.create(path, dataset)
    with pytest.raises(ValueError, match="dataset"), DeletionLedger(path, uuid4()):
        pass
    path.chmod(0o644)
    with pytest.raises(ValueError, match="0600"), DeletionLedger(path, dataset):
        pass
    path.chmod(0o600)
    with path.open("a") as output:
        output.write('{"user":')
    with pytest.raises(ValueError, match="Incomplete"), DeletionLedger(path, dataset):
        pass


def test_ledger_symlink_and_concurrent_operator_refused(tmp_path: Path) -> None:
    path, dataset = tmp_path / "ledger.jsonl", uuid4()
    DeletionLedger.create(path, dataset)
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(OSError), DeletionLedger(link, dataset):
        pass
    with (
        DeletionLedger(path, dataset),
        pytest.raises(BlockingIOError),
        DeletionLedger(path, dataset),
    ):
        pass


@pytest.mark.asyncio
async def test_obligation_survives_database_failure(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    from app.infrastructure.persistence.pilot_privacy import PilotPrivacy

    path, dataset, user = tmp_path / "ledger.jsonl", uuid4(), uuid4()
    DeletionLedger.create(path, dataset)
    privacy = PilotPrivacy()
    privacy.export = AsyncMock(return_value={})
    privacy.delete = AsyncMock(side_effect=RuntimeError("synthetic DB failure"))
    with (
        DeletionLedger(path, dataset) as ledger,
        pytest.raises(RuntimeError, match="synthetic DB failure"),
    ):
        await ledger.delete(privacy, "tester-a", user)
    assert json.loads(path.read_text().splitlines()[1])["user"] == str(user)


@pytest.mark.asyncio
async def test_fsync_failure_prevents_database_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from app.infrastructure.persistence.pilot_privacy import PilotPrivacy

    path, dataset = tmp_path / "ledger.jsonl", uuid4()
    DeletionLedger.create(path, dataset)
    privacy = PilotPrivacy()
    privacy.export = AsyncMock(return_value={})
    privacy.delete = AsyncMock()
    with DeletionLedger(path, dataset) as ledger:

        def fail_sync(fd: int) -> None:
            raise OSError("disk failed")

        monkeypatch.setattr("os.fsync", fail_sync)
        with pytest.raises(OSError, match="disk failed"):
            await ledger.delete(privacy, "tester-a", uuid4())
    privacy.delete.assert_not_awaited()
