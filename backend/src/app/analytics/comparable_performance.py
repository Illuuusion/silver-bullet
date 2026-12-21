"""Stage 10 creator-relative, publication-age performance evidence contracts."""

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from hashlib import sha256
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from app.analytics.comparable_measurements import (
    ComparableRawMetric,
    DerivedComparableMetric,
)
from app.analytics.metric_horizons import MetricHorizon, MetricHorizonValue
from app.content.datasets import canonical_bytes

PERFORMANCE_EVIDENCE_SCHEMA_VERSION = 1
PERFORMANCE_HORIZON_POLICY_VERSION = 1
COMPARISON_POLICY_VERSION = 1
METRIC_FORMULA_VERSION = 1
MINIMUM_POPULATION = 5
SUMMARY_QUANTUM = Decimal("0.000000000001")
SUPPORTED_DERIVED_METRICS = frozenset(
    (
        DerivedComparableMetric.LIKE_RATE,
        DerivedComparableMetric.COMMENT_RATE,
        DerivedComparableMetric.SHARE_RATE,
        DerivedComparableMetric.SAVE_RATE,
        DerivedComparableMetric.VIEWS_PER_REACH,
    )
)
PerformanceMetric = ComparableRawMetric | DerivedComparableMetric
EvidenceStatus = Literal[
    "comparable", "insufficient_population", "missing_target_observation", "not_comparable"
]


@dataclass(frozen=True)
class PerformanceValue:
    content_item_id: UUID
    published_at: datetime
    value: Decimal
    sources: tuple[MetricHorizonValue, ...]

    @property
    def observed_at(self) -> datetime:
        return self.sources[0].selected_observed_at

    @property
    def age_seconds(self) -> Decimal:
        delta = self.observed_at - self.published_at
        return Decimal(delta.days * 86400 + delta.seconds) + Decimal(delta.microseconds) / Decimal(
            1_000_000
        )


@dataclass(frozen=True)
class PerformanceMember:
    ordinal: int
    observation: PerformanceValue


@dataclass(frozen=True)
class PerformanceSummary:
    median: Decimal
    percentile_rank: Decimal
    difference_from_median: Decimal
    ratio_to_median: Decimal | None


@dataclass(frozen=True)
class UnavailablePerformanceEvidence:
    status: EvidenceStatus
    target_content_item_id: UUID
    metric_name: str
    horizon: MetricHorizon
    eligible_population_count: int = 0


def ordered_members(values: list[PerformanceValue]) -> tuple[PerformanceMember, ...]:
    ordered = sorted(
        values,
        key=lambda item: (
            item.published_at,
            item.content_item_id,
            tuple(source.selected_snapshot_id for source in item.sources),
        ),
    )
    return tuple(PerformanceMember(ordinal, value) for ordinal, value in enumerate(ordered))


def summarize(target: Decimal, members: tuple[PerformanceMember, ...]) -> PerformanceSummary:
    if len(members) < MINIMUM_POPULATION:
        raise ValueError("insufficient comparison population")
    values = sorted(member.observation.value for member in members)
    middle = len(values) // 2
    median = values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2
    below = sum(value < target for value in values)
    equal = sum(value == target for value in values)
    with localcontext() as context:
        context.prec = 50
        percentile = ((Decimal(below) + Decimal(equal) / 2) / Decimal(len(values))).quantize(
            SUMMARY_QUANTUM, rounding=ROUND_HALF_EVEN
        )
        ratio = (
            None
            if median == 0
            else (target / median).quantize(SUMMARY_QUANTUM, rounding=ROUND_HALF_EVEN)
        )
    return PerformanceSummary(median, percentile, target - median, ratio)


def evidence_fingerprint(
    *,
    target: PerformanceValue,
    members: tuple[PerformanceMember, ...],
    creator_id: UUID,
    social_account_id: UUID,
    provider: str,
    content_kind: str,
    metric_name: str,
    horizon: MetricHorizon,
    representation_id: UUID | None,
) -> str:
    """Address exact selected source IDs, publication times and ordered population."""
    return sha256(
        canonical_bytes(
            {
                "schema_version": PERFORMANCE_EVIDENCE_SCHEMA_VERSION,
                "horizon_policy_version": PERFORMANCE_HORIZON_POLICY_VERSION,
                "comparison_policy_version": COMPARISON_POLICY_VERSION,
                "metric_formula_version": METRIC_FORMULA_VERSION,
                "creator_id": str(creator_id),
                "social_account_id": str(social_account_id),
                "provider": provider,
                "content_kind": content_kind,
                "metric_name": metric_name,
                "horizon": horizon.value,
                "representation_id": str(representation_id) if representation_id else None,
                "target": _identity_value(target),
                "members": [_identity_value(member.observation) for member in members],
            }
        )
    ).hexdigest()


def population_fingerprint(
    *,
    members: tuple[PerformanceMember, ...],
    creator_id: UUID,
    social_account_id: UUID,
    provider: str,
    content_kind: str,
    metric_name: str,
    horizon: MetricHorizon,
) -> str:
    return sha256(
        canonical_bytes(
            {
                "comparison_policy_version": COMPARISON_POLICY_VERSION,
                "horizon_policy_version": PERFORMANCE_HORIZON_POLICY_VERSION,
                "creator_id": str(creator_id),
                "social_account_id": str(social_account_id),
                "provider": provider,
                "content_kind": content_kind,
                "metric_name": metric_name,
                "horizon": horizon.value,
                "members": [_identity_value(member.observation) for member in members],
            }
        )
    ).hexdigest()


def evidence_id(fingerprint: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"comparable-performance-v1:{fingerprint}")


def _identity_value(value: PerformanceValue) -> dict[str, object]:
    return {
        "content_item_id": str(value.content_item_id),
        "published_at": value.published_at.isoformat(),
        "value": str(value.value),
        "snapshot_ids": [str(source.selected_snapshot_id) for source in value.sources],
    }
