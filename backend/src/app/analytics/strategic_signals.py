"""Deterministic, descriptive strategic signals from immutable analytics artifacts."""

from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.analytics.creator_feature_performance_patterns import (
    CREATOR_FEATURE_PERFORMANCE_ANALYSIS_VERSION,
    CreatorFeaturePerformancePatterns,
    FeaturePerformancePattern,
)
from app.analytics.creator_profile_baselines import CreatorProfileBaseline

COVERAGE_MODERATE_THRESHOLD = Decimal("0.5")
COVERAGE_STRONG_THRESHOLD = Decimal("0.8")
OUTCOME_LEARNING_MODERATE_THRESHOLD = 5
OUTCOME_LEARNING_STRONG_THRESHOLD = 10
FEATURE_PERFORMANCE_PATTERN_SCHEMA_VERSIONS = frozenset({"1"})
FEATURE_PERFORMANCE_MINIMUM_RELATIVE_DIFFERENCE = Decimal("0.10")
FEATURE_PERFORMANCE_SIGNAL_CAP = 12
PROMOTABLE_FEATURE_PERFORMANCE_FEATURES = frozenset(
    {
        "duration_ms",
        "cuts_per_minute",
        "has_audio",
        "transcript_token_count",
        "transcript_line_count",
    }
)
PROMOTABLE_FEATURE_PERFORMANCE_METRICS = frozenset(
    {
        "views",
        "reach",
        "saves",
        "shares",
        "watch_time_total_ms",
        "watch_time_average_ms",
    }
)
_FEATURE_PRIORITY = {
    "duration_ms": 0,
    "cuts_per_minute": 1,
    "has_audio": 2,
    "transcript_token_count": 3,
    "transcript_line_count": 4,
}
_METRIC_PRIORITY = {
    "views": 0,
    "reach": 1,
    "saves": 2,
    "shares": 3,
    "watch_time_total_ms": 4,
    "watch_time_average_ms": 5,
}


class StrategicSignalCode(StrEnum):
    FEATURE_BASELINE_COVERAGE = "feature_baseline_coverage"
    TRANSCRIPT_EVIDENCE_COVERAGE = "transcript_evidence_coverage"
    VISUAL_EVIDENCE_COVERAGE = "visual_evidence_coverage"
    OUTCOME_LEARNING_AVAILABILITY = "outcome_learning_availability"
    MEDIAN_TRANSCRIPT_TOKEN_COUNT = "median_transcript_token_count"
    MEDIAN_TRANSCRIPT_LINE_COUNT = "median_transcript_line_count"
    MEDIAN_VISUAL_OBSERVATION_COUNT = "median_visual_observation_count"
    MEDIAN_VISUAL_OBSERVATION_KIND_COUNT = "median_visual_observation_kind_count"
    FEATURE_PERFORMANCE_ASSOCIATION = "feature_performance_association"


class StrategicSignalCategory(StrEnum):
    EVIDENCE_COVERAGE = "evidence_coverage"
    EVIDENCE_AVAILABILITY = "evidence_availability"
    CONTENT_STRUCTURE = "content_structure"
    CONTENT_PERFORMANCE_RELATIONSHIP = "content_performance_relationship"


class StrategicSignalBand(StrEnum):
    NO_EVIDENCE = "no_evidence"
    SPARSE = "sparse"
    MODERATE = "moderate"
    STRONG = "strong"


class StrategicSignalEvidenceTier(StrEnum):
    LIMITED = "limited"
    STRONGER_OBSERVATIONAL = "stronger_observational"


class StrategicSignalFeaturePerformanceEvidence(BaseModel):
    """Descriptive, non-causal lineage for one promoted observed association."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    feature_name: str
    grouping: str
    feature_median: Decimal | None
    performance_metric: str
    group_a_label: str
    group_a_count: int
    group_a_median_performance: Decimal
    group_b_label: str
    group_b_count: int
    group_b_median_performance: Decimal
    absolute_difference: Decimal
    relative_difference: Decimal
    direction: str
    evidence_tier: StrategicSignalEvidenceTier
    observational_only: bool = True
    source_pattern_artifact_id: UUID
    source_pattern_artifact_version: int
    source_pattern_schema_version: str
    source_pattern_key: str
    source_group_a_content_item_ids: tuple[UUID, ...] = ()
    source_group_b_content_item_ids: tuple[UUID, ...] = ()


class StrategicSignal(BaseModel):
    """A stable factual summary from one immutable creator profile baseline."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: StrategicSignalCode
    category: StrategicSignalCategory
    band: StrategicSignalBand | None
    value: Decimal | None
    reference_count: int
    source_profile_id: UUID
    source_profile_version: int
    feature_performance: StrategicSignalFeaturePerformanceEvidence | None = None


class _ContentUnderstandingEvidence(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    creator_owned_content_item_count: int
    content_items_with_feature_baseline_count: int
    content_items_considered_count: int
    transcript_evidence_content_ratio: Decimal | None
    visual_evidence_content_ratio: Decimal | None
    median_transcript_whitespace_delimited_token_count_total: Decimal | None
    median_transcript_line_count_total: Decimal | None
    median_visual_observation_count: Decimal | None
    median_visual_observation_kind_count: Decimal | None


class _OutcomeLearningEvidence(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    total_count: int


class _ProfileEvidence(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    content_understanding_evidence: _ContentUnderstandingEvidence | None = None
    outcome_learning_evidence: _OutcomeLearningEvidence | None = None


class StrategicSignalBuilder:
    """Build ordered signals from persisted profile and pattern artifact DTOs only."""

    def build(
        self,
        profile: CreatorProfileBaseline,
        feature_performance_patterns: CreatorFeaturePerformancePatterns | None = None,
    ) -> tuple[StrategicSignal, ...]:
        evidence = _ProfileEvidence.model_validate(profile.evidence)
        signals: list[StrategicSignal] = []
        if evidence.content_understanding_evidence is not None:
            content = evidence.content_understanding_evidence
            feature_coverage = _ratio(
                content.content_items_with_feature_baseline_count,
                content.creator_owned_content_item_count,
            )
            signals.extend(
                (
                    _coverage_signal(
                        StrategicSignalCode.FEATURE_BASELINE_COVERAGE,
                        feature_coverage,
                        content.creator_owned_content_item_count,
                        profile,
                    ),
                    _coverage_signal(
                        StrategicSignalCode.TRANSCRIPT_EVIDENCE_COVERAGE,
                        content.transcript_evidence_content_ratio,
                        content.content_items_considered_count,
                        profile,
                    ),
                    _coverage_signal(
                        StrategicSignalCode.VISUAL_EVIDENCE_COVERAGE,
                        content.visual_evidence_content_ratio,
                        content.content_items_considered_count,
                        profile,
                    ),
                )
            )
            for code, value in (
                (
                    StrategicSignalCode.MEDIAN_TRANSCRIPT_TOKEN_COUNT,
                    content.median_transcript_whitespace_delimited_token_count_total,
                ),
                (
                    StrategicSignalCode.MEDIAN_TRANSCRIPT_LINE_COUNT,
                    content.median_transcript_line_count_total,
                ),
                (
                    StrategicSignalCode.MEDIAN_VISUAL_OBSERVATION_COUNT,
                    content.median_visual_observation_count,
                ),
                (
                    StrategicSignalCode.MEDIAN_VISUAL_OBSERVATION_KIND_COUNT,
                    content.median_visual_observation_kind_count,
                ),
            ):
                if value is not None:
                    signals.append(
                        StrategicSignal(
                            code=code,
                            category=StrategicSignalCategory.CONTENT_STRUCTURE,
                            band=None,
                            value=value,
                            reference_count=content.content_items_considered_count,
                            source_profile_id=profile.id,
                            source_profile_version=profile.version,
                        )
                    )
        if evidence.outcome_learning_evidence is not None:
            learning_count = evidence.outcome_learning_evidence.total_count
            signals.append(
                StrategicSignal(
                    code=StrategicSignalCode.OUTCOME_LEARNING_AVAILABILITY,
                    category=StrategicSignalCategory.EVIDENCE_AVAILABILITY,
                    band=_outcome_learning_band(learning_count),
                    value=Decimal(learning_count),
                    reference_count=learning_count,
                    source_profile_id=profile.id,
                    source_profile_version=profile.version,
                )
            )
        if (
            feature_performance_patterns is not None
            and _compatible_feature_performance_patterns(feature_performance_patterns, profile)
        ):
            signals.extend(
                _promoted_feature_performance_signals(profile, feature_performance_patterns)
            )
        return tuple(signals)


def _compatible_feature_performance_patterns(
    artifact: CreatorFeaturePerformancePatterns | None, profile: CreatorProfileBaseline
) -> bool:
    return (
        artifact is not None
        and artifact.creator_id == profile.creator_id
        and artifact.schema_version in FEATURE_PERFORMANCE_PATTERN_SCHEMA_VERSIONS
        and artifact.analysis_version == CREATOR_FEATURE_PERFORMANCE_ANALYSIS_VERSION
    )


def _promoted_feature_performance_signals(
    profile: CreatorProfileBaseline,
    artifact: CreatorFeaturePerformancePatterns,
) -> tuple[StrategicSignal, ...]:
    candidates = [
        pattern
        for pattern in artifact.patterns
        if _eligible_feature_performance_pattern(pattern)
    ]
    deduplicated = _deduplicate_feature_performance_patterns(candidates)
    ranked = sorted(deduplicated, key=_feature_performance_rank)[:FEATURE_PERFORMANCE_SIGNAL_CAP]
    return tuple(_feature_performance_signal(profile, artifact, pattern) for pattern in ranked)


def _eligible_feature_performance_pattern(pattern: FeaturePerformancePattern) -> bool:
    return (
        pattern.status == "usable"
        and pattern.feature_name in PROMOTABLE_FEATURE_PERFORMANCE_FEATURES
        and pattern.metric_name in PROMOTABLE_FEATURE_PERFORMANCE_METRICS
        and pattern.direction != "equal"
        and pattern.relative_difference is not None
        and abs(pattern.relative_difference) >= FEATURE_PERFORMANCE_MINIMUM_RELATIVE_DIFFERENCE
        and pattern.group_a.median_performance is not None
        and pattern.group_b.median_performance is not None
        and pattern.absolute_difference is not None
        and _has_exact_source_partition(pattern)
    )


def _has_exact_source_partition(pattern: FeaturePerformancePattern) -> bool:
    return has_exact_feature_performance_partition(
        pattern.group_a.source_content_item_ids,
        pattern.group_a.sample_count,
        pattern.group_b.source_content_item_ids,
        pattern.group_b.sample_count,
    )


def has_exact_feature_performance_partition(
    group_a_ids: tuple[UUID, ...],
    group_a_count: int,
    group_b_ids: tuple[UUID, ...],
    group_b_count: int,
) -> bool:
    """Return whether immutable relationship lineage identifies both comparison groups."""
    return (
        bool(group_a_ids)
        and bool(group_b_ids)
        and len(group_a_ids) == group_a_count
        and len(group_b_ids) == group_b_count
        and len(set(group_a_ids)) == len(group_a_ids)
        and len(set(group_b_ids)) == len(group_b_ids)
        and not set(group_a_ids).intersection(group_b_ids)
    )


def _deduplicate_feature_performance_patterns(
    patterns: list[FeaturePerformancePattern],
) -> tuple[FeaturePerformancePattern, ...]:
    retained: dict[tuple[object, ...], FeaturePerformancePattern] = {}
    for pattern in sorted(patterns, key=_feature_performance_rank):
        key = _feature_performance_duplicate_key(pattern)
        if key not in retained:
            retained[key] = pattern
    return tuple(retained.values())


def _feature_performance_duplicate_key(pattern: FeaturePerformancePattern) -> tuple[object, ...]:
    group_a_ids = tuple(sorted(pattern.group_a.source_content_item_ids, key=str))
    group_b_ids = tuple(sorted(pattern.group_b.source_content_item_ids, key=str))
    return (
        pattern.metric_name,
        pattern.direction,
        group_a_ids,
        group_b_ids,
        pattern.group_a.median_performance,
        pattern.group_b.median_performance,
        pattern.group_a.sample_count,
        pattern.group_b.sample_count,
    )


def _feature_performance_rank(pattern: FeaturePerformancePattern) -> tuple[object, ...]:
    minimum = min(pattern.group_a.sample_count, pattern.group_b.sample_count)
    total = pattern.group_a.sample_count + pattern.group_b.sample_count
    return (
        -int(minimum >= 5),
        -minimum,
        -total,
        _METRIC_PRIORITY[pattern.metric_name],
        _FEATURE_PRIORITY[pattern.feature_name],
        -abs(pattern.relative_difference or Decimal(0)),
        pattern.group_a.label,
        pattern.group_b.label,
    )


def _feature_performance_signal(
    profile: CreatorProfileBaseline,
    artifact: CreatorFeaturePerformancePatterns,
    pattern: FeaturePerformancePattern,
) -> StrategicSignal:
    assert pattern.absolute_difference is not None
    assert pattern.relative_difference is not None
    assert pattern.group_a.median_performance is not None
    assert pattern.group_b.median_performance is not None
    tier = (
        StrategicSignalEvidenceTier.STRONGER_OBSERVATIONAL
        if min(pattern.group_a.sample_count, pattern.group_b.sample_count) >= 5
        else StrategicSignalEvidenceTier.LIMITED
    )
    payload = StrategicSignalFeaturePerformanceEvidence(
        feature_name=pattern.feature_name,
        grouping=pattern.grouping,
        feature_median=pattern.feature_median,
        performance_metric=pattern.metric_name,
        group_a_label=pattern.group_a.label,
        group_a_count=pattern.group_a.sample_count,
        group_a_median_performance=pattern.group_a.median_performance,
        group_b_label=pattern.group_b.label,
        group_b_count=pattern.group_b.sample_count,
        group_b_median_performance=pattern.group_b.median_performance,
        absolute_difference=pattern.absolute_difference,
        relative_difference=pattern.relative_difference,
        direction=pattern.direction,
        evidence_tier=tier,
        source_pattern_artifact_id=artifact.id,
        source_pattern_artifact_version=artifact.version,
        source_pattern_schema_version=artifact.schema_version,
        source_pattern_key=(
            f"{pattern.feature_name}:{pattern.metric_name}:"
            f"{pattern.group_a.label}:{pattern.group_b.label}"
        ),
        source_group_a_content_item_ids=pattern.group_a.source_content_item_ids,
        source_group_b_content_item_ids=pattern.group_b.source_content_item_ids,
    )
    return StrategicSignal(
        code=StrategicSignalCode.FEATURE_PERFORMANCE_ASSOCIATION,
        category=StrategicSignalCategory.CONTENT_PERFORMANCE_RELATIONSHIP,
        band=None,
        value=pattern.relative_difference,
        reference_count=pattern.group_a.sample_count + pattern.group_b.sample_count,
        source_profile_id=profile.id,
        source_profile_version=profile.version,
        feature_performance=payload,
    )


def _coverage_signal(
    code: StrategicSignalCode,
    value: Decimal | None,
    reference_count: int,
    profile: CreatorProfileBaseline,
) -> StrategicSignal:
    return StrategicSignal(
        code=code,
        category=StrategicSignalCategory.EVIDENCE_COVERAGE,
        band=_coverage_band(value),
        value=value,
        reference_count=reference_count,
        source_profile_id=profile.id,
        source_profile_version=profile.version,
    )


def _ratio(numerator: int, denominator: int) -> Decimal | None:
    if denominator == 0:
        return None
    return Decimal(numerator) / Decimal(denominator)


def _coverage_band(value: Decimal | None) -> StrategicSignalBand:
    if value is None:
        return StrategicSignalBand.NO_EVIDENCE
    if value < COVERAGE_MODERATE_THRESHOLD:
        return StrategicSignalBand.SPARSE
    if value < COVERAGE_STRONG_THRESHOLD:
        return StrategicSignalBand.MODERATE
    return StrategicSignalBand.STRONG


def _outcome_learning_band(count: int) -> StrategicSignalBand:
    if count == 0:
        return StrategicSignalBand.NO_EVIDENCE
    if count < OUTCOME_LEARNING_MODERATE_THRESHOLD:
        return StrategicSignalBand.SPARSE
    if count < OUTCOME_LEARNING_STRONG_THRESHOLD:
        return StrategicSignalBand.MODERATE
    return StrategicSignalBand.STRONG
