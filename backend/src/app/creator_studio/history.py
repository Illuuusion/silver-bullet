"""Opaque, scope-bound keyset cursors for authored note history."""

import base64
import json
from datetime import datetime
from uuid import UUID

from pydantic import TypeAdapter


def encode_cursor(created: datetime, identity: UUID, scope: str) -> str:
    value = json.dumps([created.isoformat(), str(identity), scope], separators=(",", ":"))
    return base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")


def decode_cursor(value: str, scope: str) -> tuple[datetime, UUID]:
    try:
        if not 1 <= len(value) <= 1024:
            raise ValueError
        data = TypeAdapter(list[str]).validate_json(
            base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True),
            strict=True,
        )
        if len(data) != 3 or data[2] != scope:
            raise ValueError
        created, identity = datetime.fromisoformat(data[0]), UUID(data[1])
        if created.tzinfo is None:
            raise ValueError
        return created, identity
    except (ValueError, TypeError, UnicodeError) as error:
        raise ValueError("Invalid history cursor") from error
