"""Immutable, creator-specific observational feature/performance patterns."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from types import TracebackType
from typing import Protocol, Self, cast
from uuid import UUID

CREATOR_FEATURE_PERFORMANCE_PATTERN_SCHEMA_VERSION = "1"
CREATOR_FEATURE_PERFORMANCE_ANALYSIS_VERSION = "creator-feature-performance-v1"
MINIMUM_GROUP_SAMPLE_COUNT = 2

SUPPORTED_PERFORMANCE_METRICS = frozenset(
    {
        "views",
        "reach",
        "likes",
        "comments",
        "shares",
        "saves",
        "watch_time_total_ms",
        "watch_time_average_ms",
    }
)
CONTENT_UNDERSTANDING_FEATURE_SCHEMA_VERSIONS = frozenset({"2", "3"})
MEDIA_FEATURE_SCHEMA_VERSIONS = frozenset({"3"})


@dataclass(frozen=True)
class LatestMetricValue:
    metric_name: str
    value: Decimal
    observed_at: datetime
    metric_snapshot_id: UUID


@dataclass(frozen=True)
class ContentFeaturePerformanceInput:
    content_item_id: UUID
    feature_baseline_id: UUID
    feature_baseline_version: int
    feature_schema_version: str
    features: dict[str, object]
    latest_metrics: tuple[LatestMetricValue, ...]


@dataclass(frozen=True)
class PatternGroup:
    label: str
    sample_count: int
    median_performance: Decimal | None
    source_content_item_ids: tuple[UUID, ...] = ()


@dataclass(frozen=True)
class FeaturePerformancePattern:
    feature_name: str
    feature_schema_versions: tuple[str, ...]
    metric_name: str
    grouping: str
    feature_median: Decimal | None
    group_a: PatternGroup
    group_b: PatternGroup
    status: str
    absolute_difference: Decimal | None
    relative_difference: Decimal | None
    direction: str


@dataclass(frozen=True)
class CreatorFeaturePerformancePatterns:
    id: UUID
    creator_id: UUID
    version: int
    schema_version: str
    analysis_version: str
    patterns: tuple[FeaturePerformancePattern, ...]
    lineage: dict[str, object]
    created_at: datetime


class CreatorFeaturePerformancePatternNotFoundError(Exception):
    """Raised when no pattern artifact exists in the creator boundary."""


class CreatorFeaturePerformancePatternRepository(Protocol):
    async def lock_creator(self, creator_id: UUID) -> bool: ...

    async def latest_inputs(
        self, creator_id: UUID
    ) -> tuple[ContentFeaturePerformanceInput, ...]: ...

    async def next_version(self, creator_id: UUID) -> int: ...

    async def create(
        self,
        creator_id: UUID,
        version: int,
        schema_version: str,
        analysis_version: str,
        evidence: dict[str, object],
        lineage: dict[str, object],
    ) -> CreatorFeaturePerformancePatterns: ...


class CreatorFeaturePerformancePatternReadRepository(Protocol):
    async def latest(self, creator_id: UUID) -> CreatorFeaturePerformancePatterns | None: ...


class CreatorFeaturePerformancePatternUnitOfWork(Protocol):
    @property
    def creator_feature_performance_patterns(
        self,
    ) -> CreatorFeaturePerformancePatternRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...


class BuildCreatorFeaturePerformancePatterns:
    def __init__(self, unit_of_work: CreatorFeaturePerformancePatternUnitOfWork) -> None:
        self._unit_of_work = unit_of_work

    async def execute(self, creator_id: UUID) -> CreatorFeaturePerformancePatterns:
        async with self._unit_of_work:
            repository = self._unit_of_work.creator_feature_performance_patterns
            if not await repository.lock_creator(creator_id):
                raise CreatorFeaturePerformancePatternNotFoundError
            inputs = await repository.latest_inputs(creator_id)
            patterns = build_feature_performance_patterns(inputs)
            lineage = feature_performance_lineage(inputs)
            artifact = await repository.create(
                creator_id,
                await repository.next_version(creator_id),
                CREATOR_FEATURE_PERFORMANCE_PATTERN_SCHEMA_VERSION,
                CREATOR_FEATURE_PERFORMANCE_ANALYSIS_VERSION,
                feature_performance_evidence(patterns),
                lineage,
            )
            await self._unit_of_work.commit()
        return artifact


class GetLatestCreatorFeaturePerformancePatterns:
    def __init__(self, repository: CreatorFeaturePerformancePatternReadRepository) -> None:
        self._repository = repository

    async def execute(self, creator_id: UUID) -> CreatorFeaturePerformancePatterns:
        artifact = await self._repository.latest(creator_id)
        if artifact is None:
            raise CreatorFeaturePerformancePatternNotFoundError
        return artifact


@dataclass(frozen=True)
class _FeatureDimension:
    name: str
    grouping: str
    schemas: frozenset[str]
    value: str | tuple[str, ...]


def build_feature_performance_patterns(
    inputs: tuple[ContentFeaturePerformanceInput, ...],
) -> tuple[FeaturePerformancePattern, ...]:
    """Compare latest observed canonical metric values within one creator only.

    Continuous values split below the creator median versus at-or-above it. Exact median
    values intentionally join the latter group, making split membership deterministic.
    """
    results: list[FeaturePerformancePattern] = []
    metrics = sorted(
        {
            metric.metric_name
            for item in inputs
            for metric in item.latest_metrics
            if metric.metric_name in SUPPORTED_PERFORMANCE_METRICS
        }
    )
    for dimension in _dimensions(inputs):
        eligible = [
            item
            for item in inputs
            if item.feature_schema_version in dimension.schemas
            and _feature_value(item.features, dimension.value) is not None
        ]
        for metric_name in metrics:
            values = _metric_values(eligible, metric_name, dimension.value)
            if dimension.grouping == "median_split":
                results.append(_continuous_pattern(dimension, metric_name, values))
            else:
                results.extend(_categorical_patterns(dimension, metric_name, values))
    return tuple(results)


def feature_performance_evidence(
    patterns: tuple[FeaturePerformancePattern, ...],
) -> dict[str, object]:
    return {
        "schema_version": CREATOR_FEATURE_PERFORMANCE_PATTERN_SCHEMA_VERSION,
        "performance_value": "latest_observed_absolute_metric_value",
        "minimum_group_sample_count": MINIMUM_GROUP_SAMPLE_COUNT,
        "patterns": [_pattern_payload(item) for item in patterns],
    }


def feature_performance_lineage(
    inputs: tuple[ContentFeaturePerformanceInput, ...],
) -> dict[str, object]:
    return {
        "content_feature_baselines": [
            {
                "content_item_id": str(item.content_item_id),
                "baseline_id": str(item.feature_baseline_id),
                "version": item.feature_baseline_version,
                "schema_version": item.feature_schema_version,
            }
            for item in sorted(inputs, key=lambda value: value.content_item_id)
        ],
        "latest_metric_snapshots": [
            {
                "content_item_id": str(item.content_item_id),
                "metric_snapshot_id": str(metric.metric_snapshot_id),
                "metric_name": metric.metric_name,
                "observed_at": metric.observed_at.isoformat(),
            }
            for item in sorted(inputs, key=lambda value: value.content_item_id)
            for metric in sorted(item.latest_metrics, key=lambda value: value.metric_name)
            if metric.metric_name in SUPPORTED_PERFORMANCE_METRICS
        ],
    }


def _dimensions(
    inputs: tuple[ContentFeaturePerformanceInput, ...],
) -> tuple[_FeatureDimension, ...]:
    del inputs
    return (
        _FeatureDimension(
            "duration_ms",
            "median_split",
            MEDIA_FEATURE_SCHEMA_VERSIONS,
            ("media_structure", "duration_ms"),
        ),
        _FeatureDimension(
            "cuts_per_minute",
            "median_split",
            MEDIA_FEATURE_SCHEMA_VERSIONS,
            ("video_structure", "cuts_per_minute"),
        ),
        _FeatureDimension(
            "has_audio",
            "categorical",
            MEDIA_FEATURE_SCHEMA_VERSIONS,
            ("media_structure", "has_audio"),
        ),
        _FeatureDimension(
            "audio_classification",
            "categorical",
            MEDIA_FEATURE_SCHEMA_VERSIONS,
            ("audio_structure", "classification"),
        ),
        _FeatureDimension(
            "transcript_token_count",
            "median_split",
            CONTENT_UNDERSTANDING_FEATURE_SCHEMA_VERSIONS,
            "transcript_whitespace_delimited_token_count_total",
        ),
        _FeatureDimension(
            "transcript_line_count",
            "median_split",
            CONTENT_UNDERSTANDING_FEATURE_SCHEMA_VERSIONS,
            "transcript_line_count_total",
        ),
        _FeatureDimension(
            "visual_observation_count",
            "median_split",
            CONTENT_UNDERSTANDING_FEATURE_SCHEMA_VERSIONS,
            "visual_observation_count",
        ),
        _FeatureDimension(
            "visual_observation_kind_count",
            "median_split",
            CONTENT_UNDERSTANDING_FEATURE_SCHEMA_VERSIONS,
            "visual_observation_kind_count",
        ),
    )


def _feature_value(features: dict[str, object], path: str | tuple[str, ...]) -> object | None:
    value: object | None = features
    parts = (path,) if isinstance(path, str) else path
    for part in parts:
        mapping = _object_mapping(value)
        if mapping is None:
            return None
        value = mapping.get(part)
    if value in (None, "unknown", "silence_or_unclassified"):
        return None
    return value


def _object_mapping(value: object | None) -> Mapping[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    return cast(Mapping[str, object], value)


def _metric_values(
    items: list[ContentFeaturePerformanceInput],
    metric_name: str,
    path: str | tuple[str, ...],
) -> list[tuple[UUID, object, Decimal]]:
    values: list[tuple[UUID, object, Decimal]] = []
    for item in items:
        metric = next(
            (value for value in item.latest_metrics if value.metric_name == metric_name), None
        )
        feature = _feature_value(item.features, path)
        if metric is not None and feature is not None:
            values.append((item.content_item_id, feature, metric.value))
    return values


def _continuous_pattern(
    dimension: _FeatureDimension,
    metric_name: str,
    values: list[tuple[UUID, object, Decimal]],
) -> FeaturePerformancePattern:
    numeric = [(content_id, Decimal(str(feature)), value) for content_id, feature, value in values]
    split = _median([feature for _, feature, _ in numeric]) if numeric else None
    lower = (
        []
        if split is None
        else [(content_id, value) for content_id, feature, value in numeric if feature < split]
    )
    higher = (
        []
        if split is None
        else [(content_id, value) for content_id, feature, value in numeric if feature >= split]
    )
    return _comparison(
        dimension, metric_name, split, "lower_than_median", lower, "at_or_above_median", higher
    )


def _categorical_patterns(
    dimension: _FeatureDimension,
    metric_name: str,
    values: list[tuple[UUID, object, Decimal]],
) -> list[FeaturePerformancePattern]:
    grouped: dict[str, list[tuple[UUID, Decimal]]] = {}
    for content_id, feature, metric in values:
        label = str(feature).lower() if isinstance(feature, bool) else str(feature)
        grouped.setdefault(label, []).append((content_id, metric))
    labels = sorted(grouped)
    if len(labels) < 2:
        return [
            _comparison(
                dimension,
                metric_name,
                None,
                labels[0] if labels else "absent",
                grouped.get(labels[0], []) if labels else [],
                "absent",
                [],
            )
        ]
    return [
        _comparison(dimension, metric_name, None, first, grouped[first], second, grouped[second])
        for index, first in enumerate(labels)
        for second in labels[index + 1 :]
    ]


def _comparison(
    dimension: _FeatureDimension,
    metric_name: str,
    feature_median: Decimal | None,
    first_label: str,
    first_values: list[tuple[UUID, Decimal]],
    second_label: str,
    second_values: list[tuple[UUID, Decimal]],
) -> FeaturePerformancePattern:
    first = PatternGroup(
        first_label,
        len(first_values),
        _median([value for _, value in first_values]),
        tuple(sorted(content_id for content_id, _ in first_values)),
    )
    second = PatternGroup(
        second_label,
        len(second_values),
        _median([value for _, value in second_values]),
        tuple(sorted(content_id for content_id, _ in second_values)),
    )
    if (
        first.sample_count < MINIMUM_GROUP_SAMPLE_COUNT
        or second.sample_count < MINIMUM_GROUP_SAMPLE_COUNT
    ):
        return FeaturePerformancePattern(
            dimension.name,
            tuple(sorted(dimension.schemas)),
            metric_name,
            dimension.grouping,
            feature_median,
            first,
            second,
            "insufficient_evidence",
            None,
            None,
            "insufficient_evidence",
        )
    assert first.median_performance is not None and second.median_performance is not None
    difference = second.median_performance - first.median_performance
    relative = None if first.median_performance == 0 else difference / first.median_performance
    direction = (
        "equal" if difference == 0 else "group_b_higher" if difference > 0 else "group_a_higher"
    )
    return FeaturePerformancePattern(
        dimension.name,
        tuple(sorted(dimension.schemas)),
        metric_name,
        dimension.grouping,
        feature_median,
        first,
        second,
        "usable",
        difference,
        relative,
        direction,
    )


def _median(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def _pattern_payload(pattern: FeaturePerformancePattern) -> dict[str, object]:
    return {
        "feature_name": pattern.feature_name,
        "feature_schema_versions": list(pattern.feature_schema_versions),
        "metric_name": pattern.metric_name,
        "grouping": pattern.grouping,
        "feature_median": _decimal_string(pattern.feature_median),
        "group_a": _group_payload(pattern.group_a),
        "group_b": _group_payload(pattern.group_b),
        "status": pattern.status,
        "absolute_difference": _decimal_string(pattern.absolute_difference),
        "relative_difference": _decimal_string(pattern.relative_difference),
        "direction": pattern.direction,
    }


def _group_payload(group: PatternGroup) -> dict[str, object]:
    return {
        "label": group.label,
        "sample_count": group.sample_count,
        "median_performance": _decimal_string(group.median_performance),
        "source_content_item_ids": [str(value) for value in group.source_content_item_ids],
    }


def _decimal_string(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def pattern_from_payload(payload: Mapping[str, object]) -> FeaturePerformancePattern:
    schemas = payload["feature_schema_versions"]
    if not isinstance(schemas, list):
        raise ValueError("feature_schema_versions must be a list")
    schema_values = cast(list[object], schemas)
    return FeaturePerformancePattern(
        feature_name=str(payload["feature_name"]),
        feature_schema_versions=tuple(str(item) for item in schema_values),
        metric_name=str(payload["metric_name"]),
        grouping=str(payload["grouping"]),
        feature_median=_decimal_from(payload.get("feature_median")),
        group_a=_group_from(payload["group_a"]),
        group_b=_group_from(payload["group_b"]),
        status=str(payload["status"]),
        absolute_difference=_decimal_from(payload.get("absolute_difference")),
        relative_difference=_decimal_from(payload.get("relative_difference")),
        direction=str(payload["direction"]),
    )


def _group_from(payload: object) -> PatternGroup:
    if not isinstance(payload, Mapping):
        raise ValueError("pattern group must be an object")
    value = cast(Mapping[str, object], payload)
    return PatternGroup(
        str(value["label"]),
        int(str(value["sample_count"])),
        _decimal_from(value.get("median_performance")),
        tuple(
            UUID(str(item))
            for item in cast(list[object], value.get("source_content_item_ids", []))
        ),
    )


def _decimal_from(value: object) -> Decimal | None:
    return None if value is None else Decimal(str(value))
