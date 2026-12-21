"""Versioned Stage 12B wire view of the committed Stage 12A context.

The V1 context fingerprint bytes are untouched. Only the model-facing projection
uses discriminated references, and the exact projection is stored with a Decision.
"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.content.datasets import canonical_bytes
from app.decision.context import (
    DecisionContextV1,
    EvidenceKind,
    SourceKind,
)
from app.decision.context import (
    EvidenceRef as ContextEvidenceRef,
)
from app.decision.context import (
    SourceIdentity as ContextSourceIdentity,
)

WIRE_VERSION = 2


class DecisionEvidenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    ref_type: Literal["evidence"]
    kind: EvidenceKind
    artifact_id: UUID

    def __hash__(self) -> int:
        return hash((self.kind, self.artifact_id))

    def context_ref(self) -> ContextEvidenceRef:
        return ContextEvidenceRef(kind=self.kind, id=self.artifact_id)


class DecisionSourceIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    ref_type: Literal["source_identity"]
    kind: SourceKind
    entity_id: UUID


def evidence_ref(ref: ContextEvidenceRef) -> DecisionEvidenceRef:
    return DecisionEvidenceRef(ref_type="evidence", kind=ref.kind, artifact_id=ref.id)


def source_identity(source: ContextSourceIdentity) -> DecisionSourceIdentity:
    return DecisionSourceIdentity(ref_type="source_identity", kind=source.kind, entity_id=source.id)


def model_context_json(context: DecisionContextV1) -> str:
    """Only reshape reference wires; every supplied fact stays in the sealed V1 context."""
    body = context.model_dump(mode="json")

    def ref(value: ContextEvidenceRef) -> dict[str, object]:
        return evidence_ref(value).model_dump(mode="json")

    def source(value: ContextSourceIdentity) -> dict[str, object]:
        return source_identity(value).model_dump(mode="json")

    for index, item in enumerate(context.recent_content):
        row = body["recent_content"][index]
        row["ref"] = ref(item.ref)
        row["representation_ref"] = (
            ref(item.representation_ref) if item.representation_ref else None
        )
        row["semantic_ref"] = ref(item.semantic_ref) if item.semantic_ref else None
    for index, item in enumerate(context.performance_evidence):
        row = body["performance_evidence"][index]
        row["ref"] = ref(item.ref)
        row["target_content_source"] = source(item.target_content_source)
        row["representation_source"] = (
            source(item.representation_source) if item.representation_source else None
        )
    for index, item in enumerate(context.association_evidence):
        body["association_evidence"][index]["ref"] = ref(item.ref)
    body["allowed_evidence_refs"] = [ref(item) for item in context.allowed_evidence_refs]
    coverage = context.coverage_evidence
    body["required_context_bounds"] = {
        "semantic_validation_status": context.evidence_quality.semantic_validation_status.value,
        "context_is_bounded": any(
            part.omitted_count > 0
            for part in (coverage.content, coverage.performance, coverage.associations)
        ),
        "contradictory_associations": context.evidence_quality.contradictory_associations,
    }
    body["decision_wire_version"] = WIRE_VERSION
    return canonical_bytes(body).decode("utf-8")
