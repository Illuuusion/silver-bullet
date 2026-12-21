"""Provider-neutral Studio contracts. AI prose is always an unverified proposal."""

from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Scene(Contract):
    start: int = Field(ge=0, le=180)
    end: int = Field(ge=1, le=180)
    action: str = Field(min_length=1, max_length=1200)
    voiceover: str = Field(max_length=1200)
    shot: str = Field(min_length=1, max_length=800)
    on_screen_text: str = Field(max_length=500)


class ReferenceUse(Contract):
    content_id: UUID
    field: Literal["caption", "transcript", "ocr"]
    quote: str = Field(min_length=8, max_length=180)
    scene_index: int = Field(ge=0, le=19)
    application: str = Field(min_length=1, max_length=500)


class IntentCoverage(Contract):
    requirement_id: str = Field(min_length=1, max_length=8)
    status: Literal["addressed", "unmet", "uncertain"]
    # This is a model-authored pointer, never a semantic verification verdict.
    field: str = Field(max_length=48)
    quote: str = Field(max_length=300)


class Script(Contract):
    title: str = Field(min_length=1, max_length=200)
    concept: str = Field(min_length=1, max_length=1600)
    hook: str = Field(min_length=1, max_length=500)
    duration_seconds: int = Field(ge=5, le=180)
    scenes: list[Scene] = Field(min_length=1, max_length=20)
    camera: str = Field(min_length=1, max_length=1600)
    lighting: str = Field(min_length=1, max_length=1000)
    sound: str = Field(min_length=1, max_length=1000)
    editing: str = Field(min_length=1, max_length=1600)
    cta: str = Field(max_length=500)
    checklist: list[str] = Field(min_length=1, max_length=12)
    reference_ids: list[UUID] = Field(max_length=5)
    reference_uses: list[ReferenceUse] = Field(
        default_factory=lambda: list[ReferenceUse](), max_length=5
    )
    creative_assumptions: list[str] = Field(max_length=10)
    reference_change_reason: str = Field(max_length=500)
    intent_coverage: list[IntentCoverage] = Field(
        default_factory=lambda: list[IntentCoverage](), max_length=40
    )

    @model_validator(mode="after")
    def timeline(self) -> "Script":
        previous = 0
        for scene in self.scenes:
            if scene.start != previous or scene.end <= scene.start:
                raise ValueError("Scenes must form a continuous positive timeline")
            previous = scene.end
        if previous != self.duration_seconds or len(set(self.reference_ids)) != len(
            self.reference_ids
        ):
            raise ValueError("Invalid timeline or duplicate reference")
        if any(len(value) > 700 for value in self.checklist + self.creative_assumptions):
            raise ValueError("Text exceeds budget")
        if len(self.model_dump_json().encode()) > 32000:
            raise ValueError("Script exceeds the editable context budget")
        return self


class ReelInterpretation(Contract):
    # These fields are model interpretations, never observations or performance facts.
    visual_description: str | None = Field(max_length=1600)
    theme: str | None = Field(max_length=500)
    hook: str | None = Field(max_length=500)
    story_structure: str | None = Field(max_length=1000)
    filming_style: str | None = Field(max_length=800)
    editing_characteristics: str | None = Field(max_length=800)
    cta: str | None = Field(max_length=500)
    unknown_fields: list[str] = Field(max_length=20)

    @model_validator(mode="after")
    def bounded_unknowns(self) -> "ReelInterpretation":
        if any(len(value) > 100 for value in self.unknown_fields):
            raise ValueError("Unknown field names exceed budget")
        return self


class MetricFact(Contract):
    id: UUID
    name: str
    value: Decimal
    observed_at: datetime
    horizon: Literal["current_observation_not_comparable"]


class ReelProfile(Contract):
    schema_version: Literal["reel-profile-v1"] = Field(alias="schema")
    readiness: Literal["completed", "partial", "metadata_only"]
    source: dict[str, JsonValue]
    observations: dict[str, JsonValue]
    ai_hypotheses: ReelInterpretation
    missing: list[str] = Field(max_length=20)
    statistical_facts: list[MetricFact] = Field(max_length=8)
    limitations: list[str] = Field(max_length=20)
    provenance: dict[str, str]
    evidence_references: list[UUID] = Field(min_length=1, max_length=10)


class SaveNote(Contract):
    note: str = Field(max_length=6000)
    language: Literal["ru", "en"]
    version: int = Field(default=0, ge=0)


class Generate(Contract):
    command_id: UUID
    version: int = Field(ge=1)
    feedback: str = Field(default="", max_length=3000)
    parent_revision: UUID | None = None


class Analyze(Contract):
    content_ids: list[UUID] = Field(min_length=1, max_length=50)


class StudioUnavailable(Exception):
    """Sanitized capability, ownership, session or source failure."""


class StudioConflict(Exception):
    """Stale edit or queue capacity reached."""


class StudioGenerationError(StudioUnavailable, ValueError):
    """A safe stage-specific code; never includes source text or model output."""

    def __init__(
        self,
        code: str,
        *,
        fields: list[str] | None = None,
        checks: list[tuple[str, list[str]]] | None = None,
    ) -> None:
        super().__init__(code)
        self.fields = fields or []
        self.checks = checks or [(code, self.fields)]


class StudioModel(Protocol):
    async def script(self, context: dict[str, object]) -> tuple[Script, str]: ...

    async def interpret(
        self, context: dict[str, object], frames: list[str]
    ) -> tuple[ReelInterpretation, str]: ...


def validate_references(script: Script, allowed: set[UUID], previous: set[UUID]) -> None:
    if not set(script.reference_ids) <= allowed:
        raise StudioGenerationError("invalid_source_reference")
    if previous - set(script.reference_ids) and (
        not script.reference_change_reason
        or script.reference_change_reason.lower() in {"none", "null", "n/a", "нет"}
    ):
        raise StudioGenerationError("reference_change_reason_required")
