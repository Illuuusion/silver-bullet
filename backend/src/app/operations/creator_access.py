"""Issue an access credential into a new private file, never stdout or logs."""

import argparse
import asyncio
import os
from pathlib import Path
from uuid import UUID

from sqlalchemy import select

from app.api.creator_auth import issue_creator_token
from app.config import get_settings
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, close_database


async def issue(creator_id: UUID, output: Path) -> None:
    try:
        async with SessionLocal() as session:
            if await session.scalar(select(Creator.id).where(Creator.id == creator_id)) is None:
                raise ValueError("Creator does not exist")
        token = issue_creator_token(creator_id, get_settings())
        descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as file:
            file.write(token)
    finally:
        await close_database()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--creator-id", required=True, type=UUID)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    asyncio.run(issue(args.creator_id, args.output))


if __name__ == "__main__":
    main()
