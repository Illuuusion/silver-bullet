"""Deterministic, descriptive Stage 11 association contracts and arithmetic."""

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from enum import StrEnum
from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid5

from app.analytics.comparable_performance import SUMMARY_QUANTUM
from app.content.datasets import canonical_bytes
from app.content.semantic_annotations import SemanticProducer

ASSOCIATION_SCHEMA_VERSION = 1
ASSOCIATION_POLICY_VERSION = 1
MINIMUM_GROUP_SIZE = 5
MINIMUM_ELIGIBLE_COHORT = 10
MAX_TOPIC_GROUPS = 64
MAX_SUMMARY_BYTES = 16384


class SemanticFeature(StrEnum):
    HOOK_PRESENT = "hook.present"
    CALL_TO_ACTION_PRESENT = "call_to_action.present"
    PRIMARY_TOPIC = "primary_topic"


class PerformanceSignal(StrEnum):
    RATIO_TO_BASELINE_MEDIAN = "ratio_to_baseline_median"


@dataclass(frozen=True)
class AssociationAnalysisDefinitionV1:
    creator_id: UUID
    social_account_id: UUID
    provider: str
    content_kind: str
    semantic_producer: SemanticProducer
    feature: SemanticFeature
    metric_name: str
    metric_unit: str
    horizon: str
    analysis_cutoff_published_at: datetime
    performance_signal: PerformanceSignal = PerformanceSignal.RATIO_TO_BASELINE_MEDIAN
    performance_schema_version: int = 1
    horizon_policy_version: int = 1
    comparison_policy_version: int = 1
    metric_formula_version: int = 1
    association_policy_version: int = ASSOCIATION_POLICY_VERSION

    def __post_init__(self) -> None:
        if (
            self.analysis_cutoff_published_at.tzinfo is None
            or self.analysis_cutoff_published_at.utcoffset() is None
        ):
            raise ValueError("analysis cutoff must be timezone aware")
        if not self.provider or self.content_kind != "short_video":
            raise ValueError("unsupported association scope")
        if self.semantic_producer.annotation_schema_version != 1:
            raise ValueError("unsupported semantic schema")
        if (
            self.performance_schema_version,
            self.horizon_policy_version,
            self.comparison_policy_version,
            self.metric_formula_version,
            self.association_policy_version,
        ) != (1, 1, 1, 1, 1):
            raise ValueError("unsupported association policy or source version")
        if self.horizon not in {"24h", "72h", "7d"}:
            raise ValueError("unsupported horizon")
        if self.metric_unit not in {"count", "milliseconds", "ratio"}:
            raise ValueError("unsupported metric unit")
        if not self.metric_name:
            raise ValueError("metric identity required")

    def canonical(self) -> dict[str, object]:
        return {
            "schema_version": ASSOCIATION_SCHEMA_VERSION,
            "association_policy_version": self.association_policy_version,
            "creator_id": str(self.creator_id),
            "social_account_id": str(self.social_account_id),
            "provider": self.provider,
            "content_kind": self.content_kind,
            "semantic_producer": self.semantic_producer.canonical(),
            "feature": self.feature.value,
            "metric_name": self.metric_name,
            "metric_unit": self.metric_unit,
            "horizon": self.horizon,
            "analysis_cutoff_published_at": self.analysis_cutoff_published_at.isoformat(),
            "performance_signal": self.performance_signal.value,
            "performance_schema_version": self.performance_schema_version,
            "horizon_policy_version": self.horizon_policy_version,
            "comparison_policy_version": self.comparison_policy_version,
            "metric_formula_version": self.metric_formula_version,
        }


@dataclass(frozen=True)
class AssociationObservation:
    content_item_id: UUID
    published_at: datetime
    representation_id: UUID
    annotation_id: UUID
    performance_evidence_id: UUID
    feature_value: str
    performance_value: Decimal

    def canonical(self) -> dict[str, str]:
        return {
            "content_item_id": str(self.content_item_id),
            "representation_id": str(self.representation_id),
            "annotation_id": str(self.annotation_id),
            "performance_evidence_id": str(self.performance_evidence_id),
            "feature_value": self.feature_value,
            "performance_value": format(self.performance_value, "f"),
        }


@dataclass(frozen=True)
class UnavailableAssociation:
    status: str
    candidate_count: int
    eligible_count: int
    excluded_missing_feature: int
    excluded_missing_performance: int


def ordered_observations(
    values: list[AssociationObservation],
) -> tuple[AssociationObservation, ...]:
    return tuple(
        sorted(
            values,
            key=lambda item: (
                item.published_at,
                item.content_item_id,
                item.annotation_id,
                item.performance_evidence_id,
            ),
        )
    )


def median(values: list[Decimal]) -> Decimal:
    ordered = sorted(values)
    if not ordered:
        raise ValueError("empty median")
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    with localcontext() as context:
        context.prec = 50
        return (ordered[middle - 1] + ordered[middle]) / 2


def summarize_groups(
    feature: SemanticFeature, members: tuple[AssociationObservation, ...]
) -> tuple[dict[str, object], int]:
    grouped: dict[str, list[Decimal]] = {}
    for member in members:
        grouped.setdefault(member.feature_value, []).append(member.performance_value)
    if feature == SemanticFeature.PRIMARY_TOPIC:
        if len(grouped) > MAX_TOPIC_GROUPS:
            raise ValueError("too_many_groups")
        represented = {
            key: values for key, values in grouped.items() if len(values) >= MINIMUM_GROUP_SIZE
        }
        if len(represented) < 2:
            raise ValueError("insufficient_group_size")
        summaries = [
            {
                "value": key,
                "count": len(represented[key]),
                "median": format(median(represented[key]), "f"),
            }
            for key in sorted(represented)
        ]
        sparse_count = sum(len(values) for key, values in grouped.items() if key not in represented)
        result: dict[str, object] = {"groups": summaries}
    else:
        if set(grouped) != {"false", "true"} or any(
            len(values) < MINIMUM_GROUP_SIZE for values in grouped.values()
        ):
            raise ValueError("insufficient_group_size")
        false_median = median(grouped["false"])
        true_median = median(grouped["true"])
        with localcontext() as context:
            context.prec = 50
            difference = true_median - false_median
            ratio = (
                None
                if false_median == 0
                else format(
                    (true_median / false_median).quantize(
                        SUMMARY_QUANTUM, rounding=ROUND_HALF_EVEN
                    ),
                    "f",
                )
            )
        result = {
            "groups": [
                {
                    "value": value,
                    "count": len(grouped[value]),
                    "median": format(median(grouped[value]), "f"),
                }
                for value in ("false", "true")
            ],
            "median_difference": format(difference, "f"),
            "median_ratio": ratio,
        }
        sparse_count = 0
    if len(canonical_bytes(result)) > MAX_SUMMARY_BYTES:
        raise ValueError("summary_too_large")
    return result, sparse_count


def cohort_fingerprint(members: tuple[AssociationObservation, ...]) -> str:
    return sha256(canonical_bytes([member.canonical() for member in members])).hexdigest()


def association_fingerprint(
    definition: AssociationAnalysisDefinitionV1,
    members: tuple[AssociationObservation, ...],
    candidate_count: int,
    excluded_missing_feature: int,
    excluded_missing_performance: int,
) -> str:
    return sha256(
        canonical_bytes(
            {
                "definition": definition.canonical(),
                "cohort_fingerprint": cohort_fingerprint(members),
                "candidate_count": candidate_count,
                "excluded_missing_feature": excluded_missing_feature,
                "excluded_missing_performance": excluded_missing_performance,
            }
        )
    ).hexdigest()


def association_id(fingerprint: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"content-performance-association-v1:{fingerprint}")
