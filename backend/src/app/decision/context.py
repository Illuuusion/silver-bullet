"""Stage 12A deterministic, bounded current-decision evidence package."""

from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from typing import Any, Literal, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.analytics.comparable_measurements import ComparableRawMetric, DerivedComparableMetric
from app.analytics.metric_horizons import MetricHorizon
from app.content.datasets import canonical_bytes

SCHEMA_VERSION = 1
SELECTION_POLICY_VERSION = 1
RECENT_CONTENT_LIMIT = 10
PERFORMANCE_LIMIT = 10
ASSOCIATION_LIMIT = 3
HISTORY_LIMIT = 5


class ClosedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class EvidenceKind(StrEnum):
    CONTENT = "content"
    REPRESENTATION = "representation"
    SEMANTIC_ANNOTATION = "semantic_annotation"
    PERFORMANCE_EVIDENCE = "performance_evidence"
    ASSOCIATION_EVIDENCE = "association_evidence"


class EvidenceRef(ClosedModel):
    kind: EvidenceKind
    id: UUID

    def __hash__(self) -> int:
        return hash((self.kind, self.id))


class SourceKind(StrEnum):
    CONTENT = "content"
    REPRESENTATION = "representation"


class SourceIdentity(ClosedModel):
    """Lineage identity only; it is not a citable evidence reference."""

    kind: SourceKind
    id: UUID


class CreatorScope(ClosedModel):
    creator_id: UUID
    social_account_id: UUID
    provider: Literal["instagram"]
    content_kind: Literal["short_video"]


class CreatorGoal(ClosedModel):
    text: str = Field(min_length=1, max_length=500)
    target_metric: Literal["views", "reach"] | None = None
    target_horizon: Literal["24h", "72h", "7d"] | None = None
    attribution: Literal["creator_request"] = "creator_request"


class CreatorConstraints(ClosedModel):
    format: str | None = Field(default=None, min_length=1, max_length=80)
    topic: str | None = Field(default=None, min_length=1, max_length=120)
    effort: str | None = Field(default=None, min_length=1, max_length=80)
    style: str | None = Field(default=None, min_length=1, max_length=120)
    attribution: Literal["creator_request"] = "creator_request"


class SemanticProducerIdentity(ClosedModel):
    provider: str
    model: str
    runtime_version: str
    config_version: str
    prompt_template_version: Literal[1]
    annotation_schema_version: Literal[1]


class ContentMissingReason(StrEnum):
    REPRESENTATION_UNAVAILABLE = "representation_unavailable"
    SEMANTIC_ANNOTATION_UNAVAILABLE = "semantic_annotation_unavailable"


class ExclusionReason(StrEnum):
    REPRESENTATION_SOURCE_MISMATCH = "representation_source_mismatch"
    UNSUPPORTED_REPRESENTATION_VERSION = "unsupported_representation_version"
    REPRESENTATION_AVAILABILITY_UNKNOWN = "representation_availability_unknown"
    REPRESENTATION_NOT_YET_AVAILABLE = "representation_not_yet_available"
    MEDIA_NOT_YET_STORED = "media_not_yet_stored"
    UNSUPPORTED_SEMANTIC_VERSION = "unsupported_semantic_version"
    SEMANTIC_AVAILABILITY_UNKNOWN = "semantic_availability_unknown"
    SEMANTIC_NOT_YET_AVAILABLE = "semantic_not_yet_available"
    SEMANTIC_INCOMPLETE = "semantic_incomplete"
    SEMANTIC_PRODUCER_MISMATCH = "semantic_producer_mismatch"
    UNSUPPORTED_PERFORMANCE_VERSION = "unsupported_performance_version"
    UNSUPPORTED_PERFORMANCE_MEASURE = "unsupported_performance_measure"
    PERFORMANCE_ARTIFACT_AVAILABILITY_UNKNOWN = "performance_artifact_availability_unknown"
    PERFORMANCE_ARTIFACT_AFTER_DECISION = "performance_artifact_after_decision"
    PERFORMANCE_PROVENANCE_INCOMPLETE = "performance_provenance_incomplete"
    PERFORMANCE_SOURCE_AVAILABILITY_UNKNOWN = "performance_source_availability_unknown"
    PERFORMANCE_SOURCE_AFTER_DECISION = "performance_source_after_decision"
    UNSUPPORTED_ASSOCIATION_VERSION = "unsupported_association_version"
    UNSUPPORTED_ASSOCIATION_DEFINITION = "unsupported_association_definition"
    ASSOCIATION_PRODUCER_MISMATCH = "association_producer_mismatch"
    UNSUPPORTED_ASSOCIATION_MEASURE = "unsupported_association_measure"
    ASSOCIATION_ARTIFACT_AVAILABILITY_UNKNOWN = "association_artifact_availability_unknown"
    ASSOCIATION_ARTIFACT_AFTER_DECISION = "association_artifact_after_decision"
    ASSOCIATION_PROVENANCE_INCOMPLETE = "association_provenance_incomplete"
    ASSOCIATION_SEMANTIC_AVAILABILITY_OR_PRODUCER = "association_semantic_availability_or_producer"
    ASSOCIATION_REPRESENTATION_AVAILABILITY = "association_representation_availability"
    ASSOCIATION_SOURCE_AVAILABILITY_UNKNOWN = "association_source_availability_unknown"
    ASSOCIATION_SOURCE_AFTER_DECISION = "association_source_after_decision"


class Exclusion(ClosedModel):
    reason: ExclusionReason
    count: int = Field(ge=1)


class RecentContent(ClosedModel):
    ref: EvidenceRef
    published_at: datetime
    representation_ref: EvidenceRef | None
    representation_version: Literal[1] | None
    representation_fingerprint: str | None
    semantic_ref: EvidenceRef | None
    semantic_producer: SemanticProducerIdentity | None
    summary: str | None
    primary_topic: str | None
    hook_present: bool | None
    call_to_action_present: bool | None
    missing: tuple[ContentMissingReason, ...]


def order_recent_content(items: tuple[RecentContent, ...]) -> tuple[RecentContent, ...]:
    return tuple(sorted(items, key=lambda row: (-row.published_at.timestamp(), str(row.ref.id))))


class PerformanceEvidence(ClosedModel):
    ref: EvidenceRef
    target_content_source: SourceIdentity
    representation_source: SourceIdentity | None
    metric: ComparableRawMetric | DerivedComparableMetric
    unit: Literal["count", "milliseconds", "ratio"]
    horizon: MetricHorizon
    target_value: str
    historical_median: str
    difference_from_median: str
    ratio_to_median: str | None
    percentile_rank: str
    member_count: int
    target_published_at: datetime
    target_observed_at: datetime
    available_at: datetime
    schema_version: Literal[1]
    horizon_policy_version: Literal[1]
    comparison_policy_version: Literal[1]
    metric_formula_version: Literal[1]


class AssociationGroup(ClosedModel):
    value: str
    count: int
    median: str


class AssociationEvidence(ClosedModel):
    ref: EvidenceRef
    schema_version: Literal[1]
    association_policy_version: Literal[1]
    performance_schema_version: Literal[1]
    horizon_policy_version: Literal[1]
    comparison_policy_version: Literal[1]
    metric_formula_version: Literal[1]
    feature: Literal["hook.present", "call_to_action.present", "primary_topic"]
    metric: ComparableRawMetric | DerivedComparableMetric
    unit: Literal["count", "milliseconds", "ratio"]
    horizon: MetricHorizon
    eligible_count: int
    candidate_count: int
    groups: tuple[AssociationGroup, ...]
    median_difference: str | None
    median_ratio: str | None
    sparse_group_count: int
    excluded_missing_feature: int
    excluded_missing_performance: int
    producer: SemanticProducerIdentity
    analysis_cutoff_published_at: datetime
    available_at: datetime
    descriptive_only: Literal[True] = True


def contradictory_association_directions(
    evidence: tuple[AssociationEvidence, ...],
) -> bool:
    return contradictory_direction_summaries(
        (row.feature, row.metric.value, row.horizon.value, row.median_difference)
        for row in evidence
    )


def contradictory_direction_summaries(
    evidence: Iterable[tuple[str, str, str, str | None]],
) -> bool:
    """Flag opposing persisted binary summaries, including those omitted by bounds."""
    directions: dict[tuple[str, str, str], set[int]] = {}
    for feature, metric, horizon, difference in evidence:
        if difference is None:
            continue
        value = Decimal(difference)
        direction = (value > 0) - (value < 0)
        if direction:
            directions.setdefault((feature, metric, horizon), set()).add(direction)
    return any(len(values) > 1 for values in directions.values())


class SelectionLimit(ClosedModel):
    selected_count: int
    eligible_count: int
    omitted_count: int
    selection_policy: str


class ContextLimits(ClosedModel):
    recent_content: int = RECENT_CONTENT_LIMIT
    performance_evidence: int = PERFORMANCE_LIMIT
    association_evidence: int = ASSOCIATION_LIMIT
    recommendation_history: int = HISTORY_LIMIT
    outcomes: int = HISTORY_LIMIT

    @model_validator(mode="after")
    def fixed_v1_bounds(self) -> "ContextLimits":
        if self.model_dump() != {
            "recent_content": RECENT_CONTENT_LIMIT,
            "performance_evidence": PERFORMANCE_LIMIT,
            "association_evidence": ASSOCIATION_LIMIT,
            "recommendation_history": HISTORY_LIMIT,
            "outcomes": HISTORY_LIMIT,
        }:
            raise ValueError("unsupported context limits")
        return self


class CoverageEvidence(ClosedModel):
    content: SelectionLimit
    representations: int
    semantic_annotations: int
    performance: SelectionLimit
    associations: SelectionLimit


class SemanticValidationStatus(StrEnum):
    UNMEASURED = "unmeasured"
    PARTIALLY_VALIDATED = "partially_validated"
    VALIDATED = "validated"


class EvidenceQualitySummary(ClosedModel):
    content_count: int
    represented_count: int
    semantic_count: int
    performance_count: int
    association_count: int
    semantic_validation_status: SemanticValidationStatus
    semantic_label_disagreement_count: int
    semantic_producer: SemanticProducerIdentity | None
    contradictory_associations: bool
    newest_evidence_at: datetime | None
    oldest_evidence_at: datetime | None
    newest_evidence_age_seconds: int | None
    descriptive_only: bool


class RoutingStatus(StrEnum):
    GENERIC_ONLY = "generic_only"
    WEAK_EVIDENCE_EXPERIMENT = "weak_evidence_experiment"
    PERSONALIZED_EXPERIMENT_READY = "personalized_experiment_ready"
    ABSTAIN = "abstain"


class SuccessMeasure(ClosedModel):
    metric: Literal["views", "reach"]
    horizon: Literal["24h", "72h", "7d"]
    unit: Literal["count"] = "count"


class DecisionContextV1(ClosedModel):
    schema_version: Literal[1] = SCHEMA_VERSION
    selection_policy_version: Literal[1] = SELECTION_POLICY_VERSION
    decision_at: datetime
    context_fingerprint: str
    creator_scope: CreatorScope
    creator_goal: CreatorGoal | None
    creator_constraints: CreatorConstraints | None
    recent_content: tuple[RecentContent, ...]
    performance_evidence: tuple[PerformanceEvidence, ...]
    association_evidence: tuple[AssociationEvidence, ...]
    coverage_evidence: CoverageEvidence
    evidence_quality: EvidenceQualitySummary
    exclusions: tuple[Exclusion, ...]
    recommendation_history_status: Literal["not_available"] = "not_available"
    recommendation_history: tuple[()] = ()
    outcome_history_status: Literal["not_available"] = "not_available"
    outcomes: tuple[()] = ()
    allowed_evidence_refs: tuple[EvidenceRef, ...]
    allowed_success_measures: tuple[SuccessMeasure, ...]
    context_limits: ContextLimits = ContextLimits()
    routing_status: RoutingStatus

    @model_validator(mode="after")
    def validate_boundary(self) -> "DecisionContextV1":
        if self.decision_at.tzinfo is None or self.decision_at.utcoffset() is None:
            raise ValueError("decision_at must be timezone aware")
        if (
            len(self.recent_content) > RECENT_CONTENT_LIMIT
            or len(self.performance_evidence) > PERFORMANCE_LIMIT
            or len(self.association_evidence) > ASSOCIATION_LIMIT
        ):
            raise ValueError("context bound exceeded")
        expected: set[EvidenceRef] = set()
        for item in self.recent_content:
            expected.add(item.ref)
            if item.representation_ref:
                expected.add(item.representation_ref)
            if item.semantic_ref:
                expected.add(item.semantic_ref)
        expected.update(row.ref for row in self.performance_evidence)
        expected.update(row.ref for row in self.association_evidence)
        if set(self.allowed_evidence_refs) != expected or len(self.allowed_evidence_refs) != len(
            expected
        ):
            raise ValueError("allowed evidence references must exactly match selected artifacts")
        body = self.model_dump(mode="json", exclude={"context_fingerprint"})
        if sha256(canonical_bytes(body)).hexdigest() != self.context_fingerprint:
            raise ValueError("context fingerprint does not match canonical content")
        return self

    def canonical_json(self) -> bytes:
        return canonical_bytes(self.model_dump(mode="json"))


def seal_context(**fields: object) -> DecisionContextV1:
    body = DecisionContextV1.model_construct(
        context_fingerprint="", **cast("dict[str, Any]", fields)
    )
    fingerprint = sha256(
        canonical_bytes(body.model_dump(mode="json", exclude={"context_fingerprint"}))
    ).hexdigest()
    return DecisionContextV1.model_validate({**fields, "context_fingerprint": fingerprint})
