"""Deterministic publication-age projections over canonical metric snapshots."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from uuid import UUID


class MetricHorizon(StrEnum):
    HOURS_24 = "24h"
    HOURS_72 = "72h"
    DAYS_7 = "7d"


METRIC_HORIZON_AGES: dict[MetricHorizon, timedelta] = {
    MetricHorizon.HOURS_24: timedelta(hours=24),
    MetricHorizon.HOURS_72: timedelta(hours=72),
    MetricHorizon.DAYS_7: timedelta(days=7),
}
METRIC_HORIZON_TOLERANCES: dict[MetricHorizon, timedelta] = {
    MetricHorizon.HOURS_24: timedelta(hours=2),
    MetricHorizon.HOURS_72: timedelta(hours=6),
    MetricHorizon.DAYS_7: timedelta(hours=12),
}


@dataclass(frozen=True)
class MetricSnapshotObservation:
    """The canonical fields needed to select one persisted metric snapshot."""

    id: UUID
    content_item_id: UUID
    metric_name: str
    metric_value: Decimal
    observed_at: datetime


@dataclass(frozen=True)
class MetricHorizonValue:
    """One selected metric value and its exact MetricSnapshot provenance."""

    content_item_id: UUID
    metric_name: str
    horizon: MetricHorizon
    target_observed_at: datetime
    selected_snapshot_id: UUID
    selected_observed_at: datetime
    age_at_observation: timedelta
    distance_from_target: timedelta
    metric_value: Decimal


def select_metric_horizon(
    *,
    content_item_id: UUID,
    published_at: datetime | None,
    metric_name: str,
    horizon: MetricHorizon,
    observations: tuple[MetricSnapshotObservation, ...],
) -> MetricHorizonValue | None:
    """Select the earliest eligible post-horizon observation, or return unavailable.

    Lifetime counters are commonly cumulative and the current metric catalog has no
    reliable cumulative/non-cumulative classification. Therefore every metric uses
    the conservative forward-only policy: an observation must be at or after the
    target age and no more than the horizon's fixed tolerance after it. The
    ordering is explicit so malformed duplicate input remains deterministic.
    Persistence already prevents same-content, same-metric, same-time duplicates.
    """

    if published_at is None:
        return None
    _require_timezone_aware(published_at, "published_at")

    target_age = METRIC_HORIZON_AGES[horizon]
    tolerance = METRIC_HORIZON_TOLERANCES[horizon]
    target_observed_at = published_at + target_age
    eligible: list[tuple[timedelta, MetricSnapshotObservation]] = []
    for observation in observations:
        if observation.content_item_id != content_item_id or observation.metric_name != metric_name:
            continue
        _require_timezone_aware(observation.observed_at, "observed_at")
        age_at_observation = observation.observed_at - published_at
        if target_age <= age_at_observation <= target_age + tolerance:
            eligible.append((age_at_observation, observation))
    if not eligible:
        return None

    age_at_observation, selected = min(
        eligible, key=lambda item: (item[0], item[1].observed_at, item[1].id)
    )
    return MetricHorizonValue(
        content_item_id=content_item_id,
        metric_name=metric_name,
        horizon=horizon,
        target_observed_at=target_observed_at,
        selected_snapshot_id=selected.id,
        selected_observed_at=selected.observed_at,
        age_at_observation=age_at_observation,
        distance_from_target=age_at_observation - target_age,
        metric_value=selected.metric_value,
    )


def select_metric_horizon_batch(
    *,
    content_item_id: UUID,
    published_at: datetime | None,
    metric_names: tuple[str, ...],
    horizon: MetricHorizon,
    observations: tuple[MetricSnapshotObservation, ...],
) -> tuple[MetricHorizonValue, ...] | None:
    """Select the earliest eligible shared observation event for all requested metrics.

    Instagram assigns one exact ``observed_at`` timestamp to every metric returned by a
    single Insights request. The timestamp is therefore the existing persisted identity
    for a coherent multi-metric observation event. Individual metric horizon values may
    still select independently; this helper is only for calculations that combine them.
    """

    if published_at is None:
        return None
    _require_timezone_aware(published_at, "published_at")

    target_age = METRIC_HORIZON_AGES[horizon]
    tolerance = METRIC_HORIZON_TOLERANCES[horizon]
    target_observed_at = published_at + target_age
    requested_metrics = frozenset(metric_names)
    candidates_by_time: dict[datetime, dict[str, list[MetricSnapshotObservation]]] = {}
    for observation in observations:
        if (
            observation.content_item_id != content_item_id
            or observation.metric_name not in requested_metrics
        ):
            continue
        _require_timezone_aware(observation.observed_at, "observed_at")
        age_at_observation = observation.observed_at - published_at
        if target_age <= age_at_observation <= target_age + tolerance:
            candidates_by_time.setdefault(observation.observed_at, {}).setdefault(
                observation.metric_name, []
            ).append(observation)

    eligible_times = [
        observed_at
        for observed_at, candidates in candidates_by_time.items()
        if requested_metrics <= candidates.keys()
    ]
    if not eligible_times:
        return None

    selected_observed_at = min(eligible_times)
    selected_by_metric = candidates_by_time[selected_observed_at]
    return tuple(
        _metric_horizon_value(
            content_item_id=content_item_id,
            metric_name=metric_name,
            horizon=horizon,
            target_observed_at=target_observed_at,
            target_age=target_age,
            selected=min(selected_by_metric[metric_name], key=lambda item: item.id),
            published_at=published_at,
        )
        for metric_name in metric_names
    )


def _metric_horizon_value(
    *,
    content_item_id: UUID,
    metric_name: str,
    horizon: MetricHorizon,
    target_observed_at: datetime,
    target_age: timedelta,
    selected: MetricSnapshotObservation,
    published_at: datetime,
) -> MetricHorizonValue:
    age_at_observation = selected.observed_at - published_at
    return MetricHorizonValue(
        content_item_id=content_item_id,
        metric_name=metric_name,
        horizon=horizon,
        target_observed_at=target_observed_at,
        selected_snapshot_id=selected.id,
        selected_observed_at=selected.observed_at,
        age_at_observation=age_at_observation,
        distance_from_target=age_at_observation - target_age,
        metric_value=selected.metric_value,
    )


def _require_timezone_aware(value: datetime, field_name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
