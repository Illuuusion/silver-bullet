"""Stage 11.5 publication-time, information-time evaluation contracts.

These functions never read Stage 10 evidence or Stage 11 associations. They select
raw, exact horizon observations with explicit first system availability.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from statistics import median
from uuid import UUID

from app.analytics.metric_horizons import (
    METRIC_HORIZON_AGES,
    MetricHorizon,
    MetricSnapshotObservation,
    select_metric_horizon,
)
from app.content.datasets import canonical_bytes

DECISION_TIME_POLICY_VERSION = 1
AVAILABILITY_POLICY_VERSION = 1
FEATURE_AVAILABILITY_POLICY_VERSION = 1
BASELINE_POLICY_VERSION = 1
SPLIT_POLICY_VERSION = 1
LABEL_POLICY_VERSION = 1
RECENT_MEMBER_LIMIT = 10
MINIMUM_BASELINE_MEMBERS = 5
LABEL_METRIC = "views"
LABEL_HORIZON = MetricHorizon.HOURS_24


class MissingReason(StrEnum):
    MISSING_PUBLICATION_TIME = "missing_publication_time"
    MISSING_METRIC = "missing_metric"
    HORIZON_NOT_MATURED = "horizon_not_matured"
    HISTORICAL_BASELINE_INSUFFICIENT = "historical_baseline_insufficient"
    HISTORICAL_OBSERVATION_NOT_AVAILABLE = "historical_observation_not_available_as_of_decision"
    SEMANTIC_FEATURE_UNAVAILABLE = "semantic_feature_unavailable"
    UNKNOWN_LEGACY_AVAILABILITY = "unknown_legacy_availability"
    DUPLICATE_REPOST_EXCLUSION = "duplicate_repost_exclusion"


@dataclass(frozen=True)
class Item:
    id: UUID
    account_id: UUID
    provider: str
    kind: str
    published_at: datetime | None
    media_sha256: str | None = None
    recorded_at: datetime | None = None


@dataclass(frozen=True)
class Observation:
    id: UUID
    content_item_id: UUID
    metric_name: str
    value: Decimal
    observed_at: datetime
    available_at: datetime | None
    recorded_at: datetime | None = None


@dataclass(frozen=True)
class SelectedValue:
    item: Item
    snapshot: Observation


@dataclass(frozen=True)
class AsOfResult:
    target: Item
    decision_time: datetime | None
    metric_name: str
    horizon: MetricHorizon
    members: tuple[SelectedValue, ...]
    median_value: Decimal | None
    reason: MissingReason | None
    excluded_unknown_availability: int
    excluded_late_availability: int

    @property
    def fingerprint(self) -> str:
        return sha256(
            canonical_bytes(
                {
                    "decision_time_policy_version": DECISION_TIME_POLICY_VERSION,
                    "availability_policy_version": AVAILABILITY_POLICY_VERSION,
                    "baseline_policy_version": BASELINE_POLICY_VERSION,
                    "horizon_policy_version": 1,
                    "target_id": str(self.target.id),
                    "account_id": str(self.target.account_id),
                    "provider": self.target.provider,
                    "kind": self.target.kind,
                    "decision_time": self.decision_time.isoformat() if self.decision_time else None,
                    "metric": self.metric_name,
                    "horizon": self.horizon.value,
                    "members": [
                        (
                            str(member.item.id),
                            member.item.published_at.isoformat()
                            if member.item.published_at is not None
                            else None,
                            str(member.snapshot.id),
                            member.snapshot.observed_at.isoformat(),
                            member.snapshot.available_at.isoformat()
                            if member.snapshot.available_at is not None
                            else None,
                            str(member.snapshot.value),
                        )
                        for member in self.members
                    ],
                    "reason": self.reason.value if self.reason else None,
                }
            )
        ).hexdigest()


def _select(
    item: Item, metric_name: str, horizon: MetricHorizon, observations: tuple[Observation, ...]
) -> Observation | None:
    selected = select_metric_horizon(
        content_item_id=item.id,
        published_at=item.published_at,
        metric_name=metric_name,
        horizon=horizon,
        observations=tuple(
            MetricSnapshotObservation(
                row.id, row.content_item_id, row.metric_name, row.value, row.observed_at
            )
            for row in observations
        ),
    )
    if selected is None:
        return None
    return next(row for row in observations if row.id == selected.selected_snapshot_id)


def as_of_baseline(
    *,
    target: Item,
    history: tuple[Item, ...],
    observations: tuple[Observation, ...],
    metric_name: str,
    horizon: MetricHorizon,
    observation_cutoff: datetime | None = None,
) -> AsOfResult:
    decision_time = target.published_at
    if decision_time is None:
        return AsOfResult(
            target,
            None,
            metric_name,
            horizon,
            (),
            None,
            MissingReason.MISSING_PUBLICATION_TIME,
            0,
            0,
        )
    if decision_time.tzinfo is None or decision_time.utcoffset() is None:
        raise ValueError("decision time must be timezone aware")
    eligible_items = sorted(
        (
            item
            for item in history
            if item.id != target.id
            and item.account_id == target.account_id
            and item.provider == target.provider
            and item.kind == target.kind
            and item.published_at is not None
            and item.published_at < decision_time
            and (item.recorded_at is None or item.recorded_at <= decision_time)
        ),
        key=lambda item: (item.published_at, item.id),
        reverse=True,
    )
    selected: list[SelectedValue] = []
    unknown = late = 0
    for item in eligible_items:
        rows = tuple(
            row
            for row in observations
            if row.content_item_id == item.id
            and row.metric_name == metric_name
            and (
                observation_cutoff is None
                or row.recorded_at is None
                or row.recorded_at <= observation_cutoff
            )
        )
        # Select from only observations actually available by the decision instant.
        # A later observation can never displace an earlier available horizon value.
        usable = tuple(
            row
            for row in rows
            if row.available_at is not None
            and row.available_at <= decision_time
            and row.observed_at <= decision_time
            and (row.recorded_at is None or row.recorded_at <= decision_time)
        )
        source = _select(item, metric_name, horizon, usable)
        if source is not None and source.value >= 0:
            selected.append(SelectedValue(item, source))
        elif _select(item, metric_name, horizon, rows) is not None:
            unknown += any(row.available_at is None for row in rows)
            late += any(
                row.available_at is not None and row.available_at > decision_time for row in rows
            )
        if len(selected) == RECENT_MEMBER_LIMIT:
            break
    members = tuple(selected)
    reason = None
    if len(members) < MINIMUM_BASELINE_MEMBERS:
        reason = (
            MissingReason.UNKNOWN_LEGACY_AVAILABILITY
            if unknown
            else MissingReason.HISTORICAL_OBSERVATION_NOT_AVAILABLE
            if late
            else MissingReason.HISTORICAL_BASELINE_INSUFFICIENT
        )
    return AsOfResult(
        target,
        decision_time,
        metric_name,
        horizon,
        members,
        Decimal(median(row.snapshot.value for row in members)) if reason is None else None,
        reason,
        unknown,
        late,
    )


def matured_label(
    *,
    target: Item,
    observations: tuple[Observation, ...],
    evaluation_cutoff: datetime,
    metric_name: str = LABEL_METRIC,
    horizon: MetricHorizon = LABEL_HORIZON,
) -> tuple[Observation | None, MissingReason | None]:
    if target.published_at is None:
        return None, MissingReason.MISSING_PUBLICATION_TIME
    if evaluation_cutoff < target.published_at + METRIC_HORIZON_AGES[horizon]:
        return None, MissingReason.HORIZON_NOT_MATURED
    rows = tuple(
        row
        for row in observations
        if row.content_item_id == target.id
        and row.metric_name == metric_name
        and row.available_at is not None
        and row.available_at <= evaluation_cutoff
        and row.observed_at <= evaluation_cutoff
        and (row.recorded_at is None or row.recorded_at <= evaluation_cutoff)
    )
    source = _select(target, metric_name, horizon, rows)
    if source is not None and source.value >= 0:
        return source, None
    all_rows = tuple(
        row
        for row in observations
        if row.content_item_id == target.id
        and row.metric_name == metric_name
        and (row.recorded_at is None or row.recorded_at <= evaluation_cutoff)
    )
    if _select(target, metric_name, horizon, all_rows) is not None:
        if any(row.available_at is None for row in all_rows):
            return None, MissingReason.UNKNOWN_LEGACY_AVAILABILITY
        return None, MissingReason.HORIZON_NOT_MATURED
    return None, MissingReason.MISSING_METRIC


def chronological_splits(items: tuple[Item, ...]) -> dict[UUID, str]:
    """Ordered thirds by account; omit earlier copies spanning partitions."""
    if len({item.account_id for item in items}) > 1:
        raise ValueError("chronological split requires one account")
    ordered = sorted(
        (item for item in items if item.published_at is not None),
        key=lambda item: (item.published_at, item.id),
    )
    if not ordered:
        return {}
    initial = {
        item.id: (
            "train"
            if i * 3 < len(ordered)
            else "validation"
            if i * 3 < 2 * len(ordered)
            else "test"
        )
        for i, item in enumerate(ordered)
    }
    rank = {"train": 0, "validation": 1, "test": 2}
    names = ("train", "validation", "test")
    time_groups: dict[datetime, int] = {}
    for item in ordered:
        assert item.published_at is not None
        time_groups[item.published_at] = max(
            time_groups.get(item.published_at, 0), rank[initial[item.id]]
        )
    initial = {
        item.id: names[time_groups[item.published_at]]
        for item in ordered
        if item.published_at is not None
    }
    groups: dict[str, int] = {}
    for item in ordered:
        if item.media_sha256:
            groups[item.media_sha256] = max(
                groups.get(item.media_sha256, 0), rank[initial[item.id]]
            )
    return {
        item.id: initial[item.id]
        for item in ordered
        if item.media_sha256 is None or rank[initial[item.id]] == groups[item.media_sha256]
    }


def rolling_training_windows(
    items: tuple[Item, ...], eligible_ids: frozenset[UUID]
) -> dict[UUID, tuple[UUID, ...]]:
    """Expanding history: each target sees eligible earlier examples only."""
    if len({item.account_id for item in items}) > 1:
        raise ValueError("rolling windows require one account")
    ordered = sorted(
        (item for item in items if item.published_at is not None),
        key=lambda item: (item.published_at, item.id),
    )
    windows: dict[UUID, tuple[UUID, ...]] = {}
    prior: list[UUID] = []
    same_time: list[UUID] = []
    current_time: datetime | None = None
    for item in ordered:
        if item.published_at != current_time:
            prior.extend(same_time)
            same_time = []
            current_time = item.published_at
        windows[item.id] = tuple(prior)
        if item.id in eligible_ids:
            same_time.append(item.id)
    return windows


def coverage_counts(reasons: tuple[MissingReason | None, ...]) -> dict[str, int]:
    counts = Counter("eligible" if reason is None else reason.value for reason in reasons)
    return dict(sorted(counts.items()))
