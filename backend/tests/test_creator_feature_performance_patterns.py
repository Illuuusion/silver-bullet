from datetime import UTC, datetime
from decimal import Decimal
from types import TracebackType
from typing import cast
from uuid import UUID, uuid4

import pytest

from app.analytics.creator_feature_performance_patterns import (
    BuildCreatorFeaturePerformancePatterns,
    ContentFeaturePerformanceInput,
    CreatorFeaturePerformancePatternNotFoundError,
    CreatorFeaturePerformancePatterns,
    FeaturePerformancePattern,
    LatestMetricValue,
    build_feature_performance_patterns,
)

CREATOR_ID = UUID("d0000000-0000-4000-8000-000000000001")
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _input(
    number: int,
    *,
    schema: str = "3",
    duration: int | None = None,
    views: int | None = None,
    has_audio: bool | None = None,
    metric_values: tuple[tuple[str, int], ...] | None = None,
) -> ContentFeaturePerformanceInput:
    features: dict[str, object] = {
        "media_structure": {"duration_ms": duration, "has_audio": has_audio},
        "video_structure": {"cuts_per_minute": "2"},
        "audio_structure": {"classification": "unknown"},
        "transcript_whitespace_delimited_token_count_total": number,
        "transcript_line_count_total": number,
        "visual_observation_count": number,
        "visual_observation_kind_count": number,
    }
    if metric_values is not None:
        metrics = tuple(
            LatestMetricValue(name, Decimal(value), NOW, uuid4())
            for name, value in metric_values
        )
    else:
        metrics = (
            ()
            if views is None
            else (LatestMetricValue("views", Decimal(views), NOW, uuid4()),)
        )
    return ContentFeaturePerformanceInput(UUID(int=number), uuid4(), 1, schema, features, metrics)


def _pattern(
    patterns: tuple[FeaturePerformancePattern, ...], feature: str, metric: str = "views"
) -> FeaturePerformancePattern:
    return next(
        item for item in patterns if item.feature_name == feature and item.metric_name == metric
    )


def test_continuous_median_split_is_deterministic_and_uses_latest_absolute_values() -> None:
    inputs = tuple(_input(index, duration=index * 1000, views=index * 10) for index in range(1, 6))
    pattern = _pattern(build_feature_performance_patterns(inputs), "duration_ms")

    assert pattern.feature_median == Decimal("3000")
    assert pattern.group_a.sample_count == 2
    assert pattern.group_b.sample_count == 3
    assert pattern.group_a.median_performance == Decimal("15")
    assert pattern.group_b.median_performance == Decimal("40")
    assert pattern.group_a.source_content_item_ids == (UUID(int=1), UUID(int=2))
    assert pattern.group_b.source_content_item_ids == (UUID(int=3), UUID(int=4), UUID(int=5))
    assert pattern.absolute_difference == Decimal("25")
    assert pattern.direction == "group_b_higher"
    assert pattern == _pattern(
        build_feature_performance_patterns(tuple(reversed(inputs))), "duration_ms"
    )


def test_exact_median_values_join_at_or_above_group_and_insufficient_evidence_is_explicit() -> None:
    inputs = tuple(_input(index, duration=index * 1000, views=index) for index in range(1, 4))
    pattern = _pattern(build_feature_performance_patterns(inputs), "duration_ms")

    assert pattern.group_a.sample_count == 1
    assert pattern.group_b.sample_count == 2
    assert pattern.status == "insufficient_evidence"
    assert pattern.absolute_difference is None


def test_schema_v2_participates_for_transcript_but_not_media_and_unknown_schema_is_excluded() -> (
    None
):
    inputs = (
        _input(1, schema="2", duration=1000, views=10),
        _input(2, schema="2", duration=2000, views=20),
        _input(3, schema="9", duration=3000, views=30),
    )
    patterns = build_feature_performance_patterns(inputs)

    transcript = _pattern(patterns, "transcript_token_count")
    assert transcript.group_a.sample_count + transcript.group_b.sample_count == 2
    duration = _pattern(patterns, "duration_ms")
    assert duration.group_a.sample_count + duration.group_b.sample_count == 0


def test_categorical_has_audio_compares_natural_groups_and_unknown_audio_is_excluded() -> None:
    inputs = (
        _input(1, has_audio=False, views=10),
        _input(2, has_audio=False, views=20),
        _input(3, has_audio=True, views=30),
        _input(4, has_audio=True, views=40),
        _input(5, has_audio=None, views=50),
    )
    pattern = _pattern(build_feature_performance_patterns(inputs), "has_audio")

    assert (pattern.group_a.label, pattern.group_a.sample_count) == ("false", 2)
    assert (pattern.group_b.label, pattern.group_b.sample_count) == ("true", 2)
    assert pattern.status == "usable"


def test_canonical_watch_time_metrics_are_independent_and_legacy_watch_time_is_ignored() -> None:
    inputs = tuple(
        _input(
            index,
            duration=index * 1000,
            metric_values=(
                ("watch_time_total_ms", index * 1_000),
                ("watch_time_average_ms", index * 10),
                ("watch_time", index * 100),
            ),
        )
        for index in range(1, 6)
    )
    patterns = build_feature_performance_patterns(inputs)
    total = _pattern(patterns, "duration_ms", "watch_time_total_ms")
    average = _pattern(patterns, "duration_ms", "watch_time_average_ms")

    assert total.group_a.median_performance == Decimal("1500")
    assert total.group_b.median_performance == Decimal("4000")
    assert total.absolute_difference == Decimal("2500")
    assert average.group_a.median_performance == Decimal("15")
    assert average.group_b.median_performance == Decimal("40")
    assert all(pattern.metric_name != "watch_time" for pattern in patterns)


def test_missing_one_canonical_watch_time_metric_does_not_exclude_the_other() -> None:
    inputs = tuple(
        _input(
            index,
            duration=index * 1000,
            metric_values=(("watch_time_total_ms", index * 1_000),),
        )
        for index in range(1, 6)
    )
    patterns = build_feature_performance_patterns(inputs)

    assert _pattern(patterns, "duration_ms", "watch_time_total_ms").status == "usable"
    assert all(pattern.metric_name != "watch_time_average_ms" for pattern in patterns)


class _Repository:
    def __init__(self, *, exists: bool = True) -> None:
        self.exists = exists
        self.created: list[CreatorFeaturePerformancePatterns] = []
        self.inputs = tuple(
            _input(index, duration=index * 1000, views=index * 10) for index in range(1, 6)
        )

    async def lock_creator(self, creator_id: UUID) -> bool:
        return self.exists and creator_id == CREATOR_ID

    async def latest_inputs(self, creator_id: UUID) -> tuple[ContentFeaturePerformanceInput, ...]:
        return self.inputs

    async def next_version(self, creator_id: UUID) -> int:
        return len(self.created) + 1

    async def create(
        self,
        creator_id: UUID,
        version: int,
        schema_version: str,
        analysis_version: str,
        evidence: dict[str, object],
        lineage: dict[str, object],
    ) -> CreatorFeaturePerformancePatterns:
        from app.analytics.creator_feature_performance_patterns import pattern_from_payload

        raw_patterns = cast(list[dict[str, object]], evidence["patterns"])
        artifact = CreatorFeaturePerformancePatterns(
            uuid4(),
            creator_id,
            version,
            schema_version,
            analysis_version,
            tuple(pattern_from_payload(item) for item in raw_patterns),
            lineage,
            NOW,
        )
        self.created.append(artifact)
        return artifact


class _Uow:
    def __init__(self, repository: _Repository) -> None:
        self.creator_feature_performance_patterns = repository
        self.committed = False

    async def __aenter__(self) -> "_Uow":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc_type, exc_value, traceback
        return None

    async def commit(self) -> None:
        self.committed = True


@pytest.mark.asyncio
async def test_generation_persists_immutable_versions_and_explicit_lineage() -> None:
    repository = _Repository()
    uow = _Uow(repository)
    service = BuildCreatorFeaturePerformancePatterns(uow)

    first = await service.execute(CREATOR_ID)
    second = await service.execute(CREATOR_ID)

    assert (first.version, second.version) == (1, 2)
    assert uow.committed
    assert len(cast(list[object], first.lineage["content_feature_baselines"])) == 5
    assert len(cast(list[object], first.lineage["latest_metric_snapshots"])) == 5


@pytest.mark.asyncio
async def test_generation_enforces_creator_ownership() -> None:
    with pytest.raises(CreatorFeaturePerformancePatternNotFoundError):
        await BuildCreatorFeaturePerformancePatterns(_Uow(_Repository(exists=False))).execute(
            CREATOR_ID
        )
