"""Exact-target admission for the disposable socket-only Linux operator profile."""

import json
import re
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.config import Settings


def socket_target(settings: Settings, target: str, dataset: UUID) -> None:
    url = make_url(settings.database_url)
    if (
        not settings.temporary_pilot_enabled
        or not settings.temporary_pilot_synthetic_only
        or not re.fullmatch(r"stage20c2h(?:_[a-z0-9_]+)?", target)
        or url.drivername != "postgresql+asyncpg"
        or url.username != "stage20c2"
        or url.password is not None
        or url.host is not None
        or url.port is not None
        or url.database != target
        or dict(url.query) != {"host": "/run/pilot-db"}
    ):
        raise ValueError("Exact disposable socket database and dataset required")
    UUID(str(dataset))


async def verify_identity(target: str, dataset: UUID, *, active: bool = False) -> None:
    from app.infrastructure.database import engine

    async with engine.connect() as connection:
        row = (
            await connection.execute(
                text("SELECT current_database(), shobj_description(oid, 'pg_database') "
                     "FROM pg_database WHERE datname=current_database()")
            )
        ).one()
    raw: object = json.loads(row[1] or "null")
    identity = cast(dict[str, object], raw) if isinstance(raw, dict) else {}
    if (
        row[0] != target
        or identity.get("schema") != "silver-bullet-socket-v1"
        or identity.get("dataset") != str(dataset)
        or identity.get("state") not in {"active", "quarantined"}
        or (active and identity["state"] != "active")
    ):
        raise ValueError("Database identity mismatch or unreconciled restore")
