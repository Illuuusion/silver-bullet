"""Offline pilot export/delete. Stop runtime writers and verify requester first."""

import argparse
import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from app.config import Settings

Settings.model_config["env_file"] = None

from app.config import get_settings  # noqa: E402
from app.infrastructure.database import close_database  # noqa: E402
from app.infrastructure.persistence.pilot_privacy import PilotPrivacy  # noqa: E402
from app.operations.pilot_deletion_ledger import DeletionLedger  # noqa: E402
from app.operations.pilot_socket import socket_target, verify_identity  # noqa: E402


def write_private_export(path: Path, payload: dict[str, object]) -> None:
    """Exclusive 0600 file; no overwrite/symlink follow and no content on stdout."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(payload, output, default=str, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["export", "delete", "reconcile"])
    parser.add_argument("handle", nargs="?")
    parser.add_argument("--expected-user-id", type=UUID)
    parser.add_argument("--offline-confirmed", action="store_true", required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--ledger", type=Path)
    parser.add_argument("--dataset-id", type=UUID)
    parser.add_argument("--target-database")
    args = parser.parse_args()
    settings = get_settings()
    if args.target_database is not None:
        if args.dataset_id is None:
            parser.error("Explicit dataset UUID required")
        socket_target(settings, args.target_database, args.dataset_id)
        await verify_identity(args.target_database, args.dataset_id)
    elif (
        not settings.temporary_pilot_enabled
        or not settings.temporary_pilot_synthetic_only
        or urlsplit(settings.database_url).hostname not in {"localhost", "127.0.0.1", "::1"}
    ):
        parser.error("Explicit synthetic pilot and loopback database required")
    if (args.action == "export") != (args.output is not None):
        parser.error("Only export requires a new private --output file")
    if args.action != "reconcile" and (not args.handle or not args.expected_user_id):
        parser.error("Handle and expected user UUID required")
    if args.action != "export" and (args.ledger is None or args.dataset_id is None):
        parser.error("Current external --ledger and --dataset-id required")
    try:
        privacy = PilotPrivacy()
        if args.action == "export":
            assert args.output is not None
            assert args.handle is not None and args.expected_user_id is not None
            write_private_export(
                args.output, await privacy.export(args.handle, args.expected_user_id)
            )
        else:
            assert args.ledger is not None and args.dataset_id is not None
            with DeletionLedger(args.ledger, args.dataset_id) as ledger:
                if args.action == "reconcile":
                    await ledger.reconcile(privacy)
                else:
                    assert args.handle is not None and args.expected_user_id is not None
                    await ledger.delete(privacy, args.handle, args.expected_user_id)
    finally:
        await close_database()


if __name__ == "__main__":
    asyncio.run(main())
