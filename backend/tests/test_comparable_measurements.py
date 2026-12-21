from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from app.analytics.comparable_measurements import (
    ComparableRawMetric,
    DerivedComparableMetric,
    build_metric_horizon_measurements,
)
from app.analytics.metric_horizons import MetricHorizon, MetricSnapshotObservation

CONTENT_ID = UUID("00000000-0000-0000-0000-000000000001")
PUBLISHED_AT = datetime(2026, 9, 1, 12, tzinfo=UTC)


def _snapshot(
    snapshot_id: int,
    metric_name: str,
    value: str,
    *,
    age: timedelta = timedelta(hours=24),
) -> MetricSnapshotObservation:
    return MetricSnapshotObservation(
        id=UUID(int=snapshot_id),
        content_item_id=CONTENT_ID,
        metric_name=metric_name,
        metric_value=Decimal(value),
        observed_at=PUBLISHED_AT + age,
    )


def _measurements(*observations: MetricSnapshotObservation, duration: str | None = "10"):
    return build_metric_horizon_measurements(
        content_item_id=CONTENT_ID,
        published_at=PUBLISHED_AT,
        duration_seconds=None if duration is None else Decimal(duration),
        horizon=MetricHorizon.HOURS_24,
        observations=observations,
    )


def test_uses_selected_horizon_values_and_retains_snapshot_provenance() -> None:
    views = _snapshot(1, "views", "120", age=timedelta(hours=25))
    reach = _snapshot(2, "reach", "100", age=timedelta(hours=24))
    latest_views = _snapshot(3, "views", "999", age=timedelta(days=10))

    result = _measurements(views, reach, latest_views)

    selected_views = result.raw_value(ComparableRawMetric.VIEWS)
    assert selected_views is not None
    assert selected_views.selected_snapshot_id == views.id
    assert result.raw_value(ComparableRawMetric.REACH) is not None
    assert result.derived_value(DerivedComparableMetric.VIEWS_PER_REACH).value is None
    assert result.derived_value(DerivedComparableMetric.VIEWS_PER_REACH).source_values == ()


@pytest.mark.parametrize(
    ("metric", "numerator", "derived"),
    [
        ("likes", "10", DerivedComparableMetric.LIKE_RATE),
        ("comments", "8", DerivedComparableMetric.COMMENT_RATE),
        ("shares", "6", DerivedComparableMetric.SHARE_RATE),
        ("saves", "4", DerivedComparableMetric.SAVE_RATE),
    ],
)
def test_reach_rates(metric: str, numerator: str, derived: DerivedComparableMetric) -> None:
    result = _measurements(_snapshot(1, metric, numerator), _snapshot(2, "reach", "100"))

    assert result.derived_value(derived).value == Decimal(numerator) / Decimal("100")


def test_views_per_reach_and_watch_fraction_use_decimal_values() -> None:
    result = _measurements(
        _snapshot(1, "views", "3"),
        _snapshot(2, "reach", "2"),
        _snapshot(3, "watch_time_average_ms", "2500"),
        duration="2.5",
    )

    assert result.derived_value(DerivedComparableMetric.VIEWS_PER_REACH).value == Decimal("1.5")
    assert result.derived_value(DerivedComparableMetric.WATCH_FRACTION).value == Decimal("1")


def test_reach_rates_select_the_earliest_coherent_observation_batch() -> None:
    early_likes = _snapshot(1, "likes", "10", age=timedelta(hours=24, minutes=5))
    early_reach = _snapshot(2, "reach", "100", age=timedelta(hours=24, minutes=40))
    coherent_likes = _snapshot(3, "likes", "20", age=timedelta(hours=25))
    coherent_reach = _snapshot(4, "reach", "200", age=timedelta(hours=25))

    result = _measurements(early_likes, early_reach, coherent_likes, coherent_reach)

    measurement = result.derived_value(DerivedComparableMetric.LIKE_RATE)
    selected_likes = result.raw_value(ComparableRawMetric.LIKES)
    selected_reach = result.raw_value(ComparableRawMetric.REACH)
    assert selected_likes is not None
    assert selected_reach is not None
    assert selected_likes.selected_snapshot_id == early_likes.id
    assert selected_reach.selected_snapshot_id == early_reach.id
    assert measurement.value == Decimal("0.1")
    assert tuple(value.selected_snapshot_id for value in measurement.source_values) == (
        coherent_likes.id,
        coherent_reach.id,
    )
    assert (
        measurement.source_values[0].selected_observed_at
        == measurement.source_values[1].selected_observed_at
    )


def test_views_per_reach_is_unavailable_when_raw_values_have_different_observation_times() -> None:
    result = _measurements(
        _snapshot(1, "views", "120", age=timedelta(hours=24, minutes=5)),
        _snapshot(2, "reach", "100", age=timedelta(hours=24, minutes=40)),
    )

    assert result.raw_value(ComparableRawMetric.VIEWS) is not None
    assert result.raw_value(ComparableRawMetric.REACH) is not None
    assert result.derived_value(DerivedComparableMetric.VIEWS_PER_REACH).value is None


def test_like_rate_is_unavailable_when_raw_values_have_different_observation_times() -> None:
    result = _measurements(
        _snapshot(1, "likes", "12", age=timedelta(hours=24, minutes=5)),
        _snapshot(2, "reach", "100", age=timedelta(hours=24, minutes=40)),
    )

    assert result.raw_value(ComparableRawMetric.LIKES) is not None
    assert result.raw_value(ComparableRawMetric.REACH) is not None
    assert result.derived_value(DerivedComparableMetric.LIKE_RATE).value is None


def test_watch_fraction_retains_decimal_duration_and_snapshot_provenance() -> None:
    watch_time = _snapshot(3, "watch_time_average_ms", "15000")
    result = _measurements(watch_time, duration="10")

    measurement = result.derived_value(DerivedComparableMetric.WATCH_FRACTION)
    assert measurement.duration_seconds == Decimal("10")
    assert isinstance(measurement.duration_seconds, Decimal)
    assert measurement.source_values == (
        result.raw_value(ComparableRawMetric.WATCH_TIME_AVERAGE_MS),
    )
    assert measurement.value == Decimal("1.5")
    assert measurement.value == (
        measurement.source_values[0].metric_value / (measurement.duration_seconds * Decimal(1000))
    )


def test_zero_watch_time_is_measured_and_watch_fraction_is_not_clamped() -> None:
    zero_watch_time = _measurements(_snapshot(1, "watch_time_average_ms", "0"), duration="10")
    replayed_watch_time = _measurements(
        _snapshot(2, "watch_time_average_ms", "15000"), duration="10"
    )

    assert zero_watch_time.derived_value(DerivedComparableMetric.WATCH_FRACTION).value == Decimal(0)
    assert (
        replayed_watch_time.derived_value(DerivedComparableMetric.WATCH_FRACTION).value
        == Decimal("1.5")
    )


def test_zero_numerator_is_measured_but_zero_denominator_is_unavailable() -> None:
    zero_numerator = _measurements(_snapshot(1, "shares", "0"), _snapshot(2, "reach", "100"))
    zero_denominator = _measurements(_snapshot(1, "shares", "10"), _snapshot(2, "reach", "0"))

    assert zero_numerator.derived_value(DerivedComparableMetric.SHARE_RATE).value == Decimal(0)
    assert zero_denominator.derived_value(DerivedComparableMetric.SHARE_RATE).value is None


@pytest.mark.parametrize(
    ("observations", "derived"),
    [
        ((_snapshot(1, "likes", "1"),), DerivedComparableMetric.LIKE_RATE),
        ((_snapshot(1, "reach", "1"),), DerivedComparableMetric.LIKE_RATE),
        ((_snapshot(1, "watch_time_average_ms", "100"),), DerivedComparableMetric.WATCH_FRACTION),
    ],
)
def test_missing_inputs_are_unavailable(
    observations: tuple[MetricSnapshotObservation, ...], derived: DerivedComparableMetric
) -> None:
    result = _measurements(*observations, duration=None)

    assert result.derived_value(derived).value is None


@pytest.mark.parametrize("duration", ["0", "-1"])
def test_non_positive_duration_makes_watch_fraction_unavailable(duration: str) -> None:
    result = _measurements(_snapshot(1, "watch_time_average_ms", "100"), duration=duration)

    assert result.derived_value(DerivedComparableMetric.WATCH_FRACTION).value is None


def test_metrics_at_another_horizon_cannot_mix_into_a_ratio() -> None:
    result = _measurements(
        _snapshot(1, "shares", "5"),
        _snapshot(2, "reach", "100", age=timedelta(hours=72)),
    )

    assert result.raw_value(ComparableRawMetric.REACH) is None
    assert result.derived_value(DerivedComparableMetric.SHARE_RATE).value is None


def test_unavailable_horizon_makes_all_dependent_derived_values_unavailable() -> None:
    result = _measurements(
        _snapshot(1, "views", "100", age=timedelta(hours=23)),
        _snapshot(2, "reach", "100", age=timedelta(hours=23)),
        _snapshot(3, "watch_time_average_ms", "100", age=timedelta(hours=23)),
    )

    assert result.raw_values == ()
    assert all(value.value is None for value in result.derived_values)
