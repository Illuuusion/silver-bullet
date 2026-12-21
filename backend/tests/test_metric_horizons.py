from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest

from app.analytics.metric_horizons import (
    METRIC_HORIZON_TOLERANCES,
    MetricHorizon,
    MetricSnapshotObservation,
    select_metric_horizon,
    select_metric_horizon_batch,
)

CONTENT_ID = UUID("00000000-0000-0000-0000-000000000001")
OTHER_CONTENT_ID = UUID("00000000-0000-0000-0000-000000000002")
PUBLISHED_AT = datetime(2026, 9, 1, 12, tzinfo=UTC)


def _snapshot(
    snapshot_id: int,
    *,
    age: timedelta,
    metric_name: str = "views",
    metric_value: str = "100",
    content_item_id: UUID = CONTENT_ID,
) -> MetricSnapshotObservation:
    return MetricSnapshotObservation(
        id=UUID(int=snapshot_id),
        content_item_id=content_item_id,
        metric_name=metric_name,
        metric_value=Decimal(metric_value),
        observed_at=PUBLISHED_AT + age,
    )


@pytest.mark.parametrize(
    ("horizon", "age"),
    [
        (MetricHorizon.HOURS_24, timedelta(hours=24)),
        (MetricHorizon.HOURS_72, timedelta(hours=72)),
        (MetricHorizon.DAYS_7, timedelta(days=7)),
    ],
)
def test_exact_canonical_horizon_observation_is_selected(
    horizon: MetricHorizon, age: timedelta
) -> None:
    snapshot = _snapshot(1, age=age)

    result = select_metric_horizon(
        content_item_id=CONTENT_ID,
        published_at=PUBLISHED_AT,
        metric_name="views",
        horizon=horizon,
        observations=(snapshot,),
    )

    assert result is not None
    assert result.selected_snapshot_id == snapshot.id
    assert result.metric_value == Decimal("100")
    assert result.content_item_id == CONTENT_ID
    assert result.metric_name == "views"
    assert result.horizon == horizon
    assert result.target_observed_at == PUBLISHED_AT + age
    assert result.selected_observed_at == snapshot.observed_at
    assert result.age_at_observation == age
    assert result.distance_from_target == timedelta(0)


def test_missing_publication_or_suitable_observation_is_unavailable() -> None:
    snapshot = _snapshot(1, age=timedelta(hours=23))

    assert (
        select_metric_horizon(
            content_item_id=CONTENT_ID,
            published_at=None,
            metric_name="views",
            horizon=MetricHorizon.HOURS_24,
            observations=(snapshot,),
        )
        is None
    )
    assert (
        select_metric_horizon(
            content_item_id=CONTENT_ID,
            published_at=PUBLISHED_AT,
            metric_name="views",
            horizon=MetricHorizon.HOURS_24,
            observations=(snapshot,),
        )
        is None
    )


def test_negative_ages_and_other_content_or_metrics_cannot_participate() -> None:
    result = select_metric_horizon(
        content_item_id=CONTENT_ID,
        published_at=PUBLISHED_AT,
        metric_name="views",
        horizon=MetricHorizon.HOURS_24,
        observations=(
            _snapshot(1, age=timedelta(hours=-1)),
            _snapshot(2, age=timedelta(hours=24), content_item_id=OTHER_CONTENT_ID),
            _snapshot(3, age=timedelta(hours=24), metric_name="likes"),
        ),
    )

    assert result is None


def test_selects_earliest_post_horizon_observation_deterministically() -> None:
    first = _snapshot(2, age=timedelta(hours=24, minutes=30), metric_value="120")
    later = _snapshot(1, age=timedelta(hours=25, minutes=30), metric_value="130")

    result = select_metric_horizon(
        content_item_id=CONTENT_ID,
        published_at=PUBLISHED_AT,
        metric_name="views",
        horizon=MetricHorizon.HOURS_24,
        observations=(later, first),
    )

    assert result is not None
    assert result.selected_snapshot_id == first.id
    assert result.distance_from_target == timedelta(minutes=30)


@pytest.mark.parametrize("horizon", list(MetricHorizon))
def test_tolerance_boundary_is_inclusive_and_observations_immediately_after_are_rejected(
    horizon: MetricHorizon,
) -> None:
    target_age = {
        MetricHorizon.HOURS_24: timedelta(hours=24),
        MetricHorizon.HOURS_72: timedelta(hours=72),
        MetricHorizon.DAYS_7: timedelta(days=7),
    }[horizon]
    tolerance = METRIC_HORIZON_TOLERANCES[horizon]
    boundary = _snapshot(1, age=target_age + tolerance)
    too_late = _snapshot(2, age=target_age + tolerance + timedelta(seconds=1))
    before = _snapshot(3, age=target_age - timedelta(minutes=1))

    selected = select_metric_horizon(
        content_item_id=CONTENT_ID,
        published_at=PUBLISHED_AT,
        metric_name="views",
        horizon=horizon,
        observations=(before, too_late, boundary),
    )

    assert selected is not None
    assert selected.selected_snapshot_id == boundary.id


def test_watch_time_average_uses_the_generic_near_horizon_semantics() -> None:
    snapshot = _snapshot(
        1,
        age=timedelta(hours=25),
        metric_name="watch_time_average_ms",
        metric_value="1234",
    )

    result = select_metric_horizon(
        content_item_id=CONTENT_ID,
        published_at=PUBLISHED_AT,
        metric_name="watch_time_average_ms",
        horizon=MetricHorizon.HOURS_24,
        observations=(snapshot,),
    )

    assert result is not None
    assert result.metric_value == Decimal("1234")


def test_equal_timestamp_tie_uses_snapshot_uuid_and_zero_remains_measured() -> None:
    higher_id = _snapshot(2, age=timedelta(hours=24), metric_value="1")
    lower_id = _snapshot(1, age=timedelta(hours=24), metric_value="0")

    result = select_metric_horizon(
        content_item_id=CONTENT_ID,
        published_at=PUBLISHED_AT,
        metric_name="views",
        horizon=MetricHorizon.HOURS_24,
        observations=(higher_id, lower_id),
    )

    assert result is not None
    assert result.selected_snapshot_id == lower_id.id
    assert result.metric_value == Decimal("0")


def test_batch_selects_earliest_shared_observation_event() -> None:
    early_likes = _snapshot(1, age=timedelta(hours=24, minutes=5), metric_name="likes")
    early_reach = _snapshot(2, age=timedelta(hours=24, minutes=40), metric_name="reach")
    coherent_likes = _snapshot(3, age=timedelta(hours=25), metric_name="likes", metric_value="20")
    coherent_reach = _snapshot(4, age=timedelta(hours=25), metric_name="reach", metric_value="200")

    result = select_metric_horizon_batch(
        content_item_id=CONTENT_ID,
        published_at=PUBLISHED_AT,
        metric_names=("likes", "reach"),
        horizon=MetricHorizon.HOURS_24,
        observations=(early_likes, early_reach, coherent_likes, coherent_reach),
    )

    assert result is not None
    assert tuple(value.selected_snapshot_id for value in result) == (
        coherent_likes.id,
        coherent_reach.id,
    )
    assert result[0].selected_observed_at == result[1].selected_observed_at


def test_batch_is_unavailable_without_a_shared_observation_event() -> None:
    result = select_metric_horizon_batch(
        content_item_id=CONTENT_ID,
        published_at=PUBLISHED_AT,
        metric_names=("views", "reach"),
        horizon=MetricHorizon.HOURS_24,
        observations=(
            _snapshot(1, age=timedelta(hours=24), metric_name="views"),
            _snapshot(2, age=timedelta(hours=25), metric_name="reach"),
        ),
    )

    assert result is None


def test_timezone_aware_publication_age_is_calculated_across_offsets() -> None:
    published_at = datetime(2026, 9, 1, 15, tzinfo=timezone(timedelta(hours=3)))
    snapshot = MetricSnapshotObservation(
        id=UUID(int=1),
        content_item_id=CONTENT_ID,
        metric_name="views",
        metric_value=Decimal("100"),
        observed_at=datetime(2026, 9, 2, 12, tzinfo=UTC),
    )

    result = select_metric_horizon(
        content_item_id=CONTENT_ID,
        published_at=published_at,
        metric_name="views",
        horizon=MetricHorizon.HOURS_24,
        observations=(snapshot,),
    )

    assert result is not None
    assert result.age_at_observation == timedelta(hours=24)


def test_naive_timestamps_are_rejected() -> None:
    with pytest.raises(ValueError, match="published_at"):
        select_metric_horizon(
            content_item_id=CONTENT_ID,
            published_at=datetime(2026, 9, 1, 12),
            metric_name="views",
            horizon=MetricHorizon.HOURS_24,
            observations=(),
        )


def test_naive_eligible_observation_is_rejected() -> None:
    snapshot = MetricSnapshotObservation(
        id=UUID(int=1),
        content_item_id=CONTENT_ID,
        metric_name="views",
        metric_value=Decimal("100"),
        observed_at=datetime(2026, 9, 2, 12),
    )

    with pytest.raises(ValueError, match="observed_at"):
        select_metric_horizon(
            content_item_id=CONTENT_ID,
            published_at=PUBLISHED_AT,
            metric_name="views",
            horizon=MetricHorizon.HOURS_24,
            observations=(snapshot,),
        )
