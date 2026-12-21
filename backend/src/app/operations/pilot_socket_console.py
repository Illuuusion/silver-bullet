"""Ledger admission used only by the private socket operator controller."""

import argparse
from pathlib import Path
from uuid import UUID

from app.config import Settings

Settings.model_config["env_file"] = None

from app.operations.pilot_deletion_ledger import DeletionLedger  # noqa: E402
from app.operations.pilot_socket import socket_target  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["create-ledger", "check-ledger"])
    parser.add_argument("--target-database", required=True)
    parser.add_argument("--dataset-id", type=UUID, required=True)
    args = parser.parse_args()
    socket_target(Settings(), args.target_database, args.dataset_id)
    path = Path("/operator/deletions.jsonl")
    if args.action == "create-ledger":
        DeletionLedger.create(path, args.dataset_id)
    else:
        with DeletionLedger(path, args.dataset_id):
            pass


if __name__ == "__main__":
    main()
