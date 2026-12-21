"""Explicit creator association and descriptive observation contracts."""

from datetime import datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class LinkDraftPublication(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content_item_id: UUID
    version: int = Field(ge=1, strict=True)
    publication_identity: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def explicit_confirmation(cls, value: object) -> object:
        if value is not True:
            raise ValueError("Explicit creator confirmation required")
        return value


class DraftPublication(BaseModel):
    caption: str | None = None
    content_item_id: UUID
    published_at: datetime
    permalink: str | None
    publication_identity: str


class DraftObservation(BaseModel):
    horizon: Literal["24h", "72h", "7d"]
    state: Literal["pending", "available", "unavailable"]


def publication_identity(
    content_id: UUID,
    account_id: UUID,
    external_id: str,
    published_at: datetime,
) -> str:
    return sha256(
        f"{content_id}\0{account_id}\0{external_id}\0{published_at.isoformat()}".encode()
    ).hexdigest()
