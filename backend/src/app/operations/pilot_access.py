"""Local offline console. Never expose as a web endpoint; never print secrets."""

import argparse
import asyncio
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from app.config import Settings

# Administrative startup must never load private dotenv files implicitly.
Settings.model_config["env_file"] = None

from app.config import get_settings  # noqa: E402
from app.infrastructure.database import close_database  # noqa: E402
from app.infrastructure.persistence.pilot_access import PilotAccess  # noqa: E402
from app.operations.pilot_socket import socket_target, verify_identity  # noqa: E402


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["provision", "revoke", "disable"])
    parser.add_argument("handle")
    parser.add_argument("--invitation-file", type=Path)
    parser.add_argument("--target-database")
    parser.add_argument("--dataset-id", type=UUID)
    args = parser.parse_args()
    settings = get_settings()
    if args.target_database is not None:
        if args.dataset_id is None:
            parser.error("Explicit dataset UUID required")
        socket_target(settings, args.target_database, args.dataset_id)
        await verify_identity(args.target_database, args.dataset_id, active=True)
    elif not settings.temporary_pilot_enabled or urlsplit(settings.database_url).hostname not in {
        "localhost",
        "127.0.0.1",
        "::1",
    }:
        parser.error("Explicit synthetic pilot with a loopback database required")
    try:
        access = PilotAccess()
        if args.action == "provision":
            if args.invitation_file is None:
                parser.error("A new private --invitation-file is required")
            # Exclusive creation before provisioning: no overwrite or symlink follow.
            fd = os.open(args.invitation_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as output:
                try:
                    secret = await access.provision(args.handle)
                    output.write(secret + "\n")
                    output.flush()
                    os.fsync(output.fileno())
                except BaseException:
                    args.invitation_file.unlink(missing_ok=True)
                    raise
        else:
            await access.revoke(args.handle, disable=args.action == "disable")
    finally:
        await close_database()


if __name__ == "__main__":
    asyncio.run(main())
