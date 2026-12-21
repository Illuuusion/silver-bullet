"""Bounded publication discovery projections, separate from authored library notes."""

import unicodedata
from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator


class HashtagSearch(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    hashtag: str = Field(max_length=100)
    confirm: Literal[True]

    @field_validator("hashtag")
    @classmethod
    def normalize(cls, value: str) -> str:
        tag = unicodedata.normalize("NFC", value.strip().removeprefix("#")).casefold()
        if not 1 <= len(tag) <= 30 or not all(c.isalnum() or c == "_" for c in tag):
            raise ValueError("Hashtag requires 1–30 letters, digits or underscores")
        if tag.isdecimal():
            raise ValueError("Hashtag must contain a letter or underscore")
        return tag


class HashtagStore(Protocol):
    async def cached(self, key: str, now: datetime) -> dict[str, Any] | None: ...

    async def cache(self, key: str, value: dict[str, Any], expires: datetime) -> None: ...

    async def reserve(self, account: str, tag: str, now: datetime) -> str: ...
