"""Exact document references; agreement acceptance is never a PD consent."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool


class LegalUnavailable(Exception):
    """No effective approved release, or confirmation references stale documents."""


class DocumentReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    document_id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")
    version: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9._-]+$")
    language: Literal["ru", "en"]
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class LegalAcceptance(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    agreement: DocumentReference
    accepted: StrictBool
    privacy: DocumentReference
    privacy_acknowledged: StrictBool


class ConsentAction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    document: DocumentReference
    action: Literal["granted", "withdrawn"]
