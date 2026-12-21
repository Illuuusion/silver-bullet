"""Hand-checkable Stage 10 statistics and exact identity tests."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.analytics.comparable_measurements import ComparableRawMetric, DerivedComparableMetric
from app.analytics.comparable_performance import (
    PerformanceMember,
    PerformanceValue,
    evidence_fingerprint,
    ordered_members,
    population_fingerprint,
    summarize,
)
from app.analytics.metric_horizons import (
    MetricHorizon,
    MetricHorizonValue,
    MetricSnapshotObservation,
)
from app.content.models import ContentItem, ContentKind
from app.infrastructure.persistence.comparable_performance import select_performance_value
from app.social.models import SocialPlatform

PUBLISHED = datetime(2026, 1, 10, tzinfo=UTC)


def observation(value: int, days_before: int = 1) -> PerformanceValue:
    content_id, snapshot_id = uuid4(), uuid4()
    published = PUBLISHED - timedelta(days=days_before)
    selected = MetricHorizonValue(
        content_item_id=content_id,
        metric_name="views",
        horizon=MetricHorizon.HOURS_24,
        target_observed_at=published + timedelta(hours=24),
        selected_snapshot_id=snapshot_id,
        selected_observed_at=published + timedelta(hours=24),
        age_at_observation=timedelta(hours=24),
        distance_from_target=timedelta(),
        metric_value=Decimal(value),
    )
    return PerformanceValue(content_id, published, Decimal(value), (selected,))


def test_hand_checked_median_percentile_difference_and_ratio() -> None:
    members = ordered_members(
        [observation(value, index) for index, value in enumerate((10, 20, 30, 40, 50), 1)]
    )
    result = summarize(Decimal(35), members)
    assert result.median == Decimal(30)
    assert result.percentile_rank == Decimal("0.600000000000")
    assert result.difference_from_median == Decimal(5)
    assert result.ratio_to_median == Decimal("1.166666666667")


def test_observation_age_preserves_microseconds() -> None:
    value = observation(10)
    source = replace(
        value.sources[0], selected_observed_at=value.observed_at + timedelta(microseconds=123456)
    )
    assert replace(value, sources=(source,)).age_seconds == Decimal("86400.123456")


def test_percentile_midrank_ties_and_zero_median() -> None:
    members = ordered_members(
        [observation(value, index) for index, value in enumerate((10, 20, 20, 20, 30), 1)]
    )
    assert summarize(Decimal(20), members).percentile_rank == Decimal("0.500000000000")
    zeros = ordered_members([observation(0, index) for index in range(1, 6)])
    result = summarize(Decimal(0), zeros)
    assert result.ratio_to_median is None
    assert result.percentile_rank == Decimal("0.500000000000")
    with pytest.raises(ValueError, match="insufficient"):
        summarize(Decimal(1), members[:4])


def test_identity_changes_when_exact_population_changes() -> None:
    target = observation(35, 0)
    members = ordered_members(
        [observation(value, index) for index, value in enumerate((10, 20, 30, 40, 50), 1)]
    )
    creator_id, account_id = uuid4(), uuid4()

    def population_hash(values: tuple[PerformanceMember, ...]) -> str:
        return population_fingerprint(
            members=values,
            creator_id=creator_id,
            social_account_id=account_id,
            provider="instagram",
            content_kind="short_video",
            metric_name="views",
            horizon=MetricHorizon.HOURS_24,
        )

    original = population_hash(members)
    changed = population_hash(
        ordered_members([*[member.observation for member in members], observation(60, 6)])
    )
    assert original != changed
    assert evidence_fingerprint(
        target=target,
        members=members,
        creator_id=creator_id,
        social_account_id=account_id,
        provider="instagram",
        content_kind="short_video",
        metric_name="views",
        horizon=MetricHorizon.HOURS_24,
        representation_id=None,
    ) != evidence_fingerprint(
        target=target,
        members=members,
        creator_id=creator_id,
        social_account_id=account_id,
        provider="instagram",
        content_kind="short_video",
        metric_name="views",
        horizon=MetricHorizon.HOURS_24,
        representation_id=uuid4(),
    )


def test_stage_10_uses_exact_forward_horizon_and_no_interpolation() -> None:
    item_id = uuid4()
    item = ContentItem(
        id=item_id,
        social_account_id=uuid4(),
        platform=SocialPlatform.INSTAGRAM,
        external_content_id="fixture",
        kind=ContentKind.SHORT_VIDEO,
        published_at=PUBLISHED,
        raw_payload={},
        fetched_at=PUBLISHED,
    )

    def snapshot(value: int, age: timedelta) -> MetricSnapshotObservation:
        return MetricSnapshotObservation(uuid4(), item_id, "views", Decimal(value), PUBLISHED + age)

    exact = snapshot(20, timedelta(hours=24))
    inside = snapshot(30, timedelta(hours=25))
    outside = snapshot(40, timedelta(hours=27))
    before = snapshot(10, timedelta(hours=23))
    negative = snapshot(5, timedelta(hours=-1))
    selected = select_performance_value(
        item,
        ComparableRawMetric.VIEWS,
        MetricHorizon.HOURS_24,
        (inside, exact, outside, before, negative),
    )
    assert selected is not None and selected.sources[0].selected_snapshot_id == exact.id
    selected = select_performance_value(
        item, ComparableRawMetric.VIEWS, MetricHorizon.HOURS_24, (inside,)
    )
    assert selected is not None and selected.sources[0].selected_snapshot_id == inside.id
    assert (
        select_performance_value(
            item, ComparableRawMetric.VIEWS, MetricHorizon.HOURS_24, (before, outside)
        )
        is None
    )
    assert (
        select_performance_value(
            item, ComparableRawMetric.VIEWS, MetricHorizon.HOURS_24, (negative,)
        )
        is None
    )


def test_derived_metric_requires_shared_event_and_positive_denominator() -> None:
    item_id = uuid4()
    item = ContentItem(
        id=item_id,
        social_account_id=uuid4(),
        platform=SocialPlatform.INSTAGRAM,
        external_content_id="rates",
        kind=ContentKind.SHORT_VIDEO,
        published_at=PUBLISHED,
        raw_payload={},
        fetched_at=PUBLISHED,
    )

    def source(name: str, value: int, age: timedelta) -> MetricSnapshotObservation:
        return MetricSnapshotObservation(uuid4(), item_id, name, Decimal(value), PUBLISHED + age)

    likes = source("likes", 0, timedelta(hours=24))
    reach = source("reach", 10, timedelta(hours=24))
    zero = select_performance_value(
        item, DerivedComparableMetric.LIKE_RATE, MetricHorizon.HOURS_24, (likes, reach)
    )
    assert zero is not None and zero.value == 0 and len(zero.sources) == 2
    rounded = select_performance_value(
        item,
        DerivedComparableMetric.LIKE_RATE,
        MetricHorizon.HOURS_24,
        (source("likes", 1, timedelta(hours=24)), source("reach", 3, timedelta(hours=24))),
    )
    assert rounded is not None and rounded.value == Decimal("0.333333333333")
    assert (
        select_performance_value(
            item, DerivedComparableMetric.LIKE_RATE, MetricHorizon.HOURS_24, (likes,)
        )
        is None
    )
    assert (
        select_performance_value(
            item,
            DerivedComparableMetric.LIKE_RATE,
            MetricHorizon.HOURS_24,
            (likes, source("reach", 10, timedelta(hours=25))),
        )
        is None
    )
    assert (
        select_performance_value(
            item,
            DerivedComparableMetric.LIKE_RATE,
            MetricHorizon.HOURS_24,
            (likes, source("reach", 0, timedelta(hours=24))),
        )
        is None
    )
