"""Small immutable handoff contract; canonical Stage 9 inputs remain the authority."""

from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class RepresentationAssemblyInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    asset_id: UUID
    source_revision: int = Field(ge=1)
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    schema_version: int = Field(default=1, ge=1, le=1)
    representation_version: int = Field(default=1, ge=1, le=1)
    video_analysis_id: UUID
    transcript_id: UUID | None = None
    audio_analysis_id: UUID | None = None
    ocr_analysis_id: UUID | None = None


@dataclass(frozen=True)
class RepresentationAssemblyResult:
    status: str
    representation_id: UUID | None = None


class InvalidRepresentationAssemblyError(ValueError):
    """Validated source facts cannot be assembled; park instead of retrying forever."""
