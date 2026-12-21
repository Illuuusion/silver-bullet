"""Derived, same-horizon performance measurements over canonical snapshots."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from app.analytics.metric_horizons import (
    MetricHorizon,
    MetricHorizonValue,
    MetricSnapshotObservation,
    select_metric_horizon,
    select_metric_horizon_batch,
)


class ComparableRawMetric(StrEnum):
    VIEWS = "views"
    REACH = "reach"
    LIKES = "likes"
    COMMENTS = "comments"
    SHARES = "shares"
    SAVES = "saves"
    WATCH_TIME_AVERAGE_MS = "watch_time_average_ms"


class DerivedComparableMetric(StrEnum):
    LIKE_RATE = "like_rate"
    COMMENT_RATE = "comment_rate"
    SHARE_RATE = "share_rate"
    SAVE_RATE = "save_rate"
    VIEWS_PER_REACH = "views_per_reach"
    WATCH_FRACTION = "watch_fraction"


@dataclass(frozen=True)
class DerivedComparableMeasurement:
    """One derived value and the selected same-horizon raw sources used to calculate it."""

    metric: DerivedComparableMetric
    value: Decimal | None
    source_values: tuple[MetricHorizonValue, ...]
    duration_seconds: Decimal | None = None


@dataclass(frozen=True)
class MetricHorizonMeasurements:
    """Non-persisted comparable measurements for one content item and one horizon."""

    content_item_id: UUID
    horizon: MetricHorizon
    raw_values: tuple[MetricHorizonValue, ...]
    derived_values: tuple[DerivedComparableMeasurement, ...]

    def raw_value(self, metric: ComparableRawMetric) -> MetricHorizonValue | None:
        return next((value for value in self.raw_values if value.metric_name == metric), None)

    def derived_value(self, metric: DerivedComparableMetric) -> DerivedComparableMeasurement:
        return next(value for value in self.derived_values if value.metric == metric)


def build_metric_horizon_measurements(
    *,
    content_item_id: UUID,
    published_at: datetime | None,
    duration_seconds: Decimal | None,
    horizon: MetricHorizon,
    observations: tuple[MetricSnapshotObservation, ...],
) -> MetricHorizonMeasurements:
    """Project raw and derived measurements from valid snapshots at one horizon.

    No raw value is substituted with a latest snapshot. A derived value is unavailable
    whenever an input is unavailable, or when a ratio denominator is zero. Duration is
    canonical decimal seconds and is converted exactly to milliseconds for watch_fraction.
    Ratios are intentionally not clamped: providers may legitimately report watch time
    exceeding content duration because of replay or looping behavior.
    """

    raw_by_metric = {
        metric: select_metric_horizon(
            content_item_id=content_item_id,
            published_at=published_at,
            metric_name=metric,
            horizon=horizon,
            observations=observations,
        )
        for metric in ComparableRawMetric
    }
    raw_values = tuple(value for value in raw_by_metric.values() if value is not None)
    derived_values = (
        _ratio(
            DerivedComparableMetric.LIKE_RATE,
            ComparableRawMetric.LIKES,
            content_item_id,
            published_at,
            horizon,
            observations,
        ),
        _ratio(
            DerivedComparableMetric.COMMENT_RATE,
            ComparableRawMetric.COMMENTS,
            content_item_id,
            published_at,
            horizon,
            observations,
        ),
        _ratio(
            DerivedComparableMetric.SHARE_RATE,
            ComparableRawMetric.SHARES,
            content_item_id,
            published_at,
            horizon,
            observations,
        ),
        _ratio(
            DerivedComparableMetric.SAVE_RATE,
            ComparableRawMetric.SAVES,
            content_item_id,
            published_at,
            horizon,
            observations,
        ),
        _ratio(
            DerivedComparableMetric.VIEWS_PER_REACH,
            ComparableRawMetric.VIEWS,
            content_item_id,
            published_at,
            horizon,
            observations,
        ),
        _watch_fraction(raw_by_metric, duration_seconds),
    )
    return MetricHorizonMeasurements(
        content_item_id=content_item_id,
        horizon=horizon,
        raw_values=raw_values,
        derived_values=derived_values,
    )


def _ratio(
    metric: DerivedComparableMetric,
    numerator_metric: ComparableRawMetric,
    content_item_id: UUID,
    published_at: datetime | None,
    horizon: MetricHorizon,
    observations: tuple[MetricSnapshotObservation, ...],
) -> DerivedComparableMeasurement:
    sources = select_metric_horizon_batch(
        content_item_id=content_item_id,
        published_at=published_at,
        metric_names=(numerator_metric, ComparableRawMetric.REACH),
        horizon=horizon,
        observations=observations,
    )
    value = None
    if sources is not None and sources[1].metric_value != Decimal(0):
        numerator, denominator = sources
        value = numerator.metric_value / denominator.metric_value
    return DerivedComparableMeasurement(
        metric=metric,
        value=value,
        source_values=() if sources is None else sources,
    )


def _watch_fraction(
    raw_by_metric: dict[ComparableRawMetric, MetricHorizonValue | None],
    duration_seconds: Decimal | None,
) -> DerivedComparableMeasurement:
    watch_time = raw_by_metric[ComparableRawMetric.WATCH_TIME_AVERAGE_MS]
    value = None
    if watch_time is not None and duration_seconds is not None:
        duration_ms = duration_seconds * Decimal(1000)
        if duration_ms > Decimal(0):
            value = watch_time.metric_value / duration_ms
    return DerivedComparableMeasurement(
        metric=DerivedComparableMetric.WATCH_FRACTION,
        value=value,
        source_values=() if watch_time is None else (watch_time,),
        duration_seconds=duration_seconds,
    )
