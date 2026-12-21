from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from app.analytics.creator_feature_performance_patterns import (
    CREATOR_FEATURE_PERFORMANCE_ANALYSIS_VERSION,
    CreatorFeaturePerformancePatterns,
    FeaturePerformancePattern,
    PatternGroup,
    pattern_from_payload,
)
from app.analytics.creator_profile_baselines import CreatorProfileBaseline
from app.analytics.strategic_signals import (
    FEATURE_PERFORMANCE_MINIMUM_RELATIVE_DIFFERENCE,
    FEATURE_PERFORMANCE_SIGNAL_CAP,
    StrategicSignal,
    StrategicSignalBuilder,
    StrategicSignalCode,
    StrategicSignalEvidenceTier,
    StrategicSignalFeaturePerformanceEvidence,
)

CREATOR_ID = UUID("d0000000-0000-4000-8000-000000000001")
PROFILE_ID = UUID("11111111-1111-1111-1111-111111111111")
ARTIFACT_ID = UUID("22222222-2222-2222-2222-222222222222")
NOW = datetime(2026, 9, 13, tzinfo=UTC)


def test_promotion_is_conservative_and_preserves_typed_lineage() -> None:
    artifact = _artifact(
        _pattern("duration_ms", "views", relative="0.10", group_sizes=(4, 5)),
        _pattern("duration_ms", "likes"),
        _pattern("visual_observation_count", "views"),
        _pattern("has_audio", "views", relative=None),
        _pattern("cuts_per_minute", "views", direction="equal"),
        _pattern("duration_ms", "views", status="insufficient_evidence"),
    )

    signals = StrategicSignalBuilder().build(_profile(), artifact)

    promoted = _promoted_payloads(signals)
    assert len(promoted) == 1
    payload = promoted[0]
    assert payload.feature_name == "duration_ms"
    assert payload.performance_metric == "views"
    assert payload.relative_difference == FEATURE_PERFORMANCE_MINIMUM_RELATIVE_DIFFERENCE
    assert payload.evidence_tier is StrategicSignalEvidenceTier.LIMITED
    assert payload.observational_only
    assert payload.source_pattern_artifact_id == ARTIFACT_ID
    assert payload.source_pattern_artifact_version == 7
    assert payload.source_group_a_content_item_ids


def test_promotion_tiers_and_ranking_prefer_evidence_over_effect_size() -> None:
    artifact = _artifact(
        _pattern("duration_ms", "views", relative="0.90", group_sizes=(2, 2)),
        _pattern("cuts_per_minute", "reach", relative="0.20", group_sizes=(5, 6)),
    )

    promoted = _promoted_payloads(StrategicSignalBuilder().build(_profile(), artifact))

    assert [item.feature_name for item in promoted] == [
        "cuts_per_minute",
        "duration_ms",
    ]
    assert promoted[0].evidence_tier is (
        StrategicSignalEvidenceTier.STRONGER_OBSERVATIONAL
    )
    assert promoted[1].evidence_tier is StrategicSignalEvidenceTier.LIMITED


def test_identical_partition_duplicate_is_suppressed_deterministically() -> None:
    shared_a = (UUID(int=1), UUID(int=2), UUID(int=3), UUID(int=4))
    shared_b = (UUID(int=5), UUID(int=6), UUID(int=7), UUID(int=8), UUID(int=9))
    artifact = _artifact(
        _pattern(
            "transcript_line_count",
            "views",
            group_a_ids=tuple(reversed(shared_a)),
            group_b_ids=tuple(reversed(shared_b)),
        ),
        _pattern(
            "transcript_token_count",
            "views",
            group_a_ids=shared_a,
            group_b_ids=shared_b,
        ),
        _pattern("transcript_line_count", "reach", group_a_ids=shared_a, group_b_ids=shared_b),
        _pattern(
            "transcript_line_count",
            "views",
            group_a_ids=(UUID(int=10), UUID(int=11), UUID(int=12), UUID(int=13)),
            group_b_ids=(UUID(int=14), UUID(int=15), UUID(int=16), UUID(int=17), UUID(int=18)),
        ),
    )

    promoted = _promoted_payloads(StrategicSignalBuilder().build(_profile(), artifact))

    pairs = [
        (item.feature_name, item.performance_metric)
        for item in promoted
    ]
    assert pairs == [
        ("transcript_token_count", "views"),
        ("transcript_line_count", "views"),
        ("transcript_line_count", "reach"),
    ]


def test_promotion_cap_and_input_order_are_deterministic() -> None:
    patterns = tuple(
        _pattern("duration_ms", metric, relative="0.20", group_sizes=(5, 5), identity_offset=index)
        for index, metric in enumerate(
            ("views", "reach", "saves", "shares", "watch_time_total_ms", "watch_time_average_ms")
        )
    ) + tuple(
        _pattern(
            "cuts_per_minute",
            metric,
            relative="0.30",
            group_sizes=(5, 5),
            identity_offset=index + 10,
        )
        for index, metric in enumerate(
            ("views", "reach", "saves", "shares", "watch_time_total_ms", "watch_time_average_ms")
        )
    ) + (_pattern("has_audio", "views", relative="0.40", group_sizes=(5, 5), identity_offset=20),)

    first = _promoted_payloads(StrategicSignalBuilder().build(_profile(), _artifact(*patterns)))
    second = _promoted_payloads(
        StrategicSignalBuilder().build(_profile(), _artifact(*reversed(patterns)))
    )

    assert len(first) == FEATURE_PERFORMANCE_SIGNAL_CAP
    assert first == second


def test_unknown_pattern_schema_or_analysis_version_is_not_promoted() -> None:
    assert not _promoted_payloads(
        StrategicSignalBuilder().build(_profile(), _artifact(_pattern(), schema_version="9"))
    )
    assert not _promoted_payloads(
        StrategicSignalBuilder().build(_profile(), _artifact(_pattern(), analysis_version="future"))
    )


def test_missing_pattern_artifact_leaves_existing_signal_families_unchanged() -> None:
    baseline = _profile()
    assert StrategicSignalBuilder().build(baseline) == StrategicSignalBuilder().build(
        baseline, None
    )


@pytest.mark.parametrize(
    "group_a_ids,group_b_ids",
    (
        ((), (UUID(int=10), UUID(int=11), UUID(int=12), UUID(int=13), UUID(int=14))),
        (
            (UUID(int=1), UUID(int=2)),
            (UUID(int=10), UUID(int=11), UUID(int=12), UUID(int=13), UUID(int=14)),
        ),
        (
            (UUID(int=1), UUID(int=2), UUID(int=3), UUID(int=4)),
            (UUID(int=10), UUID(int=11)),
        ),
        (
            (UUID(int=1), UUID(int=1), UUID(int=2), UUID(int=3)),
            (UUID(int=10), UUID(int=11), UUID(int=12), UUID(int=13), UUID(int=14)),
        ),
        (
            (UUID(int=1), UUID(int=2), UUID(int=3), UUID(int=4)),
            (UUID(int=4), UUID(int=11), UUID(int=12), UUID(int=13), UUID(int=14)),
        ),
    ),
)
def test_malformed_source_partitions_are_not_promoted(
    group_a_ids: tuple[UUID, ...], group_b_ids: tuple[UUID, ...]
) -> None:
    artifact = _artifact(_pattern(group_a_ids=group_a_ids, group_b_ids=group_b_ids))

    assert not _promoted_payloads(StrategicSignalBuilder().build(_profile(), artifact))


def test_historical_schema_one_pattern_without_partitions_remains_readable_but_is_not_promoted(
) -> None:
    historical = pattern_from_payload(
        {
            "feature_name": "duration_ms",
            "feature_schema_versions": ["3"],
            "metric_name": "views",
            "grouping": "median_split",
            "feature_median": "10",
            "group_a": {
                "label": "lower_than_median",
                "sample_count": 4,
                "median_performance": "100",
            },
            "group_b": {
                "label": "at_or_above_median",
                "sample_count": 5,
                "median_performance": "120",
            },
            "status": "usable",
            "absolute_difference": "20",
            "relative_difference": "0.20",
            "direction": "group_b_higher",
        }
    )

    assert historical.group_a.source_content_item_ids == ()
    assert not _promoted_payloads(StrategicSignalBuilder().build(_profile(), _artifact(historical)))


def _profile() -> CreatorProfileBaseline:
    return CreatorProfileBaseline(
        id=PROFILE_ID,
        creator_id=CREATOR_ID,
        version=3,
        schema_version="6",
        evidence={},
        created_at=NOW,
    )


def _artifact(
    *patterns: FeaturePerformancePattern,
    schema_version: str = "1",
    analysis_version: str = CREATOR_FEATURE_PERFORMANCE_ANALYSIS_VERSION,
) -> CreatorFeaturePerformancePatterns:
    return CreatorFeaturePerformancePatterns(
        id=ARTIFACT_ID,
        creator_id=CREATOR_ID,
        version=7,
        schema_version=schema_version,
        analysis_version=analysis_version,
        patterns=patterns,
        lineage={},
        created_at=NOW,
    )


def _pattern(
    feature_name: str = "duration_ms",
    metric_name: str = "views",
    *,
    status: str = "usable",
    relative: str | None = "0.20",
    direction: str = "group_b_higher",
    group_sizes: tuple[int, int] = (4, 5),
    group_a_ids: tuple[UUID, ...] | None = None,
    group_b_ids: tuple[UUID, ...] | None = None,
    identity_offset: int = 0,
) -> FeaturePerformancePattern:
    first_count, second_count = group_sizes
    return FeaturePerformancePattern(
        feature_name=feature_name,
        feature_schema_versions=("3",),
        metric_name=metric_name,
        grouping="median_split",
        feature_median=Decimal("10"),
        group_a=PatternGroup(
            "lower_than_median",
            first_count,
            Decimal("100"),
            group_a_ids
            if group_a_ids is not None
            else tuple(
                UUID(int=index + identity_offset * 100)
                for index in range(1, first_count + 1)
            ),
        ),
        group_b=PatternGroup(
            "at_or_above_median",
            second_count,
            Decimal("120"),
            group_b_ids
            if group_b_ids is not None
            else tuple(
                UUID(int=index + identity_offset * 100)
                for index in range(100, 100 + second_count)
            ),
        ),
        status=status,
        absolute_difference=Decimal("20") if relative is not None else None,
        relative_difference=None if relative is None else Decimal(relative),
        direction=direction,
    )


def _promoted_payloads(
    signals: tuple[StrategicSignal, ...],
) -> list[StrategicSignalFeaturePerformanceEvidence]:
    return [
        signal.feature_performance
        for signal in signals
        if signal.code is StrategicSignalCode.FEATURE_PERFORMANCE_ASSOCIATION
        and signal.feature_performance is not None
    ]
