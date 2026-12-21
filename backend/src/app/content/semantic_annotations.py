"""Text-first Semantic Annotation V1 contracts and pure evidence projection."""

from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.content.datasets import canonical_bytes
from app.content.models import ContentRepresentation

ANNOTATION_SCHEMA_VERSION = 1
PROMPT_TEMPLATE_VERSION = 1
MAX_PAYLOAD_BYTES = 4096
MAX_TRANSCRIPT_SEGMENTS = 80
MAX_OCR_FRAMES = 40
MAX_CUTS = 80
MAX_TRANSCRIPT_CHARS = 12000
MAX_OCR_CHARS = 4000


class SemanticAnnotationError(ValueError):
    pass


class SemanticProviderUnavailableError(SemanticAnnotationError):
    pass


class SemanticProviderOutputError(SemanticAnnotationError):
    pass


class EvidenceReferenceError(SemanticAnnotationError):
    pass


class SemanticFact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=500)
    evidence_refs: list[str] = Field(min_length=1, max_length=12)


class SemanticTopic(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=120)
    evidence_refs: list[str] = Field(min_length=1, max_length=12)


class SemanticPresence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    present: bool
    description: str | None = Field(default=None, min_length=1, max_length=300)
    evidence_refs: list[str] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def evidence_matches_presence(self) -> "SemanticPresence":
        if self.present and (self.description is None or not self.evidence_refs):
            raise ValueError("present semantic field needs description and evidence")
        if not self.present and (self.description is not None or self.evidence_refs):
            raise ValueError("absent semantic field cannot assert description or evidence")
        return self


class SemanticAnnotationPayloadV1(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    content_summary: SemanticFact | None
    primary_topic: SemanticTopic | None
    hook: SemanticPresence
    call_to_action: SemanticPresence


@dataclass(frozen=True)
class SemanticProducer:
    provider: str
    model: str
    runtime_version: str
    config_version: str
    prompt_template_version: int = PROMPT_TEMPLATE_VERSION
    annotation_schema_version: int = ANNOTATION_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if any(
            not value
            for value in (self.provider, self.model, self.runtime_version, self.config_version)
        ):
            raise ValueError("complete semantic producer identity required")
        if self.annotation_schema_version < 1 or self.prompt_template_version < 1:
            raise ValueError("unsupported semantic contract")

    def canonical(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "model": self.model,
            "runtime_version": self.runtime_version,
            "config_version": self.config_version,
            "prompt_template_version": self.prompt_template_version,
            "annotation_schema_version": self.annotation_schema_version,
        }


@dataclass(frozen=True)
class SemanticInputV1:
    representation_id: UUID
    duration_seconds: str
    evidence: tuple[dict[str, object], ...]
    labels: dict[str, tuple[str, str]]  # local label -> (kind, canonical UUID)

    def provider_body(self) -> dict[str, object]:
        return {
            "duration_seconds": self.duration_seconds,
            "evidence": list(self.evidence),
            "allowed_evidence_refs": list(self.labels),
        }


def _sample(items: list[dict[str, object]], limit: int) -> list[dict[str, object]]:
    """Keep first, last, and evenly spaced interior entries, without duplicates."""
    if len(items) <= limit:
        return items
    indices = [(index * (len(items) - 1)) // (limit - 1) for index in range(limit)]
    return [items[index] for index in indices]


def build_semantic_input(representation: ContentRepresentation) -> SemanticInputV1:
    timeline = representation.evidence.get("timeline")
    if not isinstance(timeline, list):
        raise SemanticAnnotationError("representation timeline is invalid")
    kinds = ("transcript_segment", "ocr_frame", "cut")
    limits = (MAX_TRANSCRIPT_SEGMENTS, MAX_OCR_FRAMES, MAX_CUTS)
    char_limits = (MAX_TRANSCRIPT_CHARS, MAX_OCR_CHARS, 0)
    prefixes = ("T", "O", "C")
    selected: list[dict[str, object]] = []
    labels: dict[str, tuple[str, str]] = {}
    for kind, limit, char_limit, prefix in zip(kinds, limits, char_limits, prefixes, strict=True):
        rows = [
            cast(dict[str, object], row)
            for row in cast(list[object], timeline)
            if isinstance(row, dict) and cast(dict[str, object], row).get("kind") == kind
        ]
        rows.sort(key=lambda row: (int(str(row.get("ordinal"))), str(row.get("id"))))
        chosen = _sample(rows, limit)
        remaining = char_limit
        for index, row in enumerate(chosen):
            raw_id = str(row.get("id"))
            try:
                UUID(raw_id)
            except ValueError as error:
                raise SemanticAnnotationError("representation evidence ID is invalid") from error
            label = f"{prefix}{index}"
            event: dict[str, object] = {
                "ref": label,
                "kind": kind,
                "timestamp_seconds": row.get("timestamp_seconds"),
            }
            if kind == "transcript_segment":
                event["end_seconds"] = row.get("end_seconds")
            if kind != "cut":
                source = (
                    row.get("text") if kind == "transcript_segment" else row.get("recognized_text")
                )
                if not isinstance(source, str):
                    raise SemanticAnnotationError("representation text evidence is invalid")
                # Equal per-entry cap prevents one long item from consuming the whole budget.
                allowance = min(remaining, max(1, char_limit // limit))
                event["text"] = source[:allowance]
                remaining -= len(str(event["text"]))
            selected.append(event)
            if raw_id in (value[1] for value in labels.values()):
                raise SemanticAnnotationError("duplicate representation evidence ID")
            labels[label] = (kind, raw_id)
    return SemanticInputV1(
        representation_id=representation.id,
        duration_seconds=str(representation.evidence.get("duration_seconds")),
        evidence=tuple(selected),
        labels=labels,
    )


def representation_fingerprint(representation: ContentRepresentation) -> str:
    return sha256(
        canonical_bytes(
            {
                "id": str(representation.id),
                "input_sha256": representation.input_sha256,
                "source_sha256": representation.source_sha256,
                "evidence": representation.evidence,
            }
        )
    ).hexdigest()


def input_fingerprint(
    source_fingerprint: str, input_data: SemanticInputV1, producer: SemanticProducer
) -> str:
    return sha256(
        canonical_bytes(
            {
                "source": source_fingerprint,
                "representation_id": str(input_data.representation_id),
                "producer": producer.canonical(),
                "input": input_data.provider_body(),
            }
        )
    ).hexdigest()


def annotation_identity(
    representation_id: UUID, source_fingerprint: str, producer: SemanticProducer
) -> str:
    return sha256(
        canonical_bytes(
            {
                "representation_id": str(representation_id),
                "source": source_fingerprint,
                "producer": producer.canonical(),
            }
        )
    ).hexdigest()


def validate_and_resolve(
    payload: SemanticAnnotationPayloadV1, input_data: SemanticInputV1
) -> SemanticAnnotationPayloadV1:
    data = payload.model_dump(mode="json")
    for field in ("content_summary", "primary_topic", "hook", "call_to_action"):
        fact = data[field]
        if fact is None:
            continue
        refs = fact["evidence_refs"]
        if len(refs) != len(set(refs)):
            raise EvidenceReferenceError("duplicate evidence reference")
        resolved: list[str] = []
        for label in refs:
            if label not in input_data.labels:
                raise EvidenceReferenceError(f"unknown evidence label: {label}")
            kind, canonical_id = input_data.labels[label]
            if kind == "cut" and field != "hook":
                raise EvidenceReferenceError("structural cut cannot support textual semantics")
            resolved.append(canonical_id)
        if field == "hook" and refs and all(input_data.labels[label][0] == "cut" for label in refs):
            raise EvidenceReferenceError("hook requires textual evidence")
        fact["evidence_refs"] = resolved
    return SemanticAnnotationPayloadV1.model_validate(data)


class SemanticAnnotationProvider(Protocol):
    producer: SemanticProducer

    async def annotate(self, input_data: SemanticInputV1) -> SemanticAnnotationPayloadV1: ...


EMPTY_PAYLOAD = SemanticAnnotationPayloadV1(
    content_summary=None,
    primary_topic=None,
    hook=SemanticPresence(present=False),
    call_to_action=SemanticPresence(present=False),
)


def bounded_payload_bytes(payload: SemanticAnnotationPayloadV1) -> bytes:
    serialized = canonical_bytes(payload.model_dump(mode="json"))
    if len(serialized) > MAX_PAYLOAD_BYTES:
        raise SemanticAnnotationError("semantic payload exceeds V1 bound")
    return serialized
