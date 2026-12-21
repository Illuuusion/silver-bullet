"""Deterministic evidence derived only from canonical metric snapshots."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True)
class MetricObservation:
    metric_name: str
    metric_value: Decimal
    observed_at: datetime


@dataclass(frozen=True)
class MetricEvidence:
    metric_name: str
    first_value: Decimal
    first_observed_at: datetime
    latest_value: Decimal
    latest_observed_at: datetime
    absolute_change: Decimal
    observation_count: int
    signed_change: Decimal | None = None


@dataclass(frozen=True)
class CreatorMetricObservation:
    """A canonical observation with its source content identity for creator aggregation."""

    content_item_id: UUID
    metric_name: str
    metric_value: Decimal
    observed_at: datetime


@dataclass(frozen=True)
class CreatorMetricEvidence:
    """Distribution of latest per-content observations for one creator metric."""

    metric_name: str
    minimum_value: Decimal
    median_value: Decimal
    maximum_value: Decimal
    earliest_observed_at: datetime
    latest_observed_at: datetime
    contributing_content_count: int
    observation_count: int


class ContentPerformanceEvidenceNotFoundError(Exception):
    """Raised when a content item is absent or outside the creator boundary."""


class ContentPerformanceEvidenceRepository(Protocol):
    async def metric_history(
        self, creator_id: UUID, content_item_id: UUID
    ) -> tuple[MetricObservation, ...] | None: ...


class CreatorPerformanceEvidenceRepository(Protocol):
    async def creator_metric_history(
        self, creator_id: UUID
    ) -> tuple[CreatorMetricObservation, ...]: ...


class ContentPerformanceEvidence:
    def __init__(self, repository: ContentPerformanceEvidenceRepository) -> None:
        self._repository = repository

    async def execute(self, creator_id: UUID, content_item_id: UUID) -> tuple[MetricEvidence, ...]:
        observations = await self._repository.metric_history(creator_id, content_item_id)
        if observations is None:
            raise ContentPerformanceEvidenceNotFoundError
        return content_metric_evidence(observations)


def content_metric_evidence(
    observations: tuple[MetricObservation, ...],
) -> tuple[MetricEvidence, ...]:
    """Derive deterministic per-content metric facts from canonical snapshots."""

    grouped: dict[str, list[MetricObservation]] = {}
    for observation in observations:
        grouped.setdefault(observation.metric_name, []).append(observation)
    return tuple(
        MetricEvidence(
            metric_name=name,
            first_value=ordered[0].metric_value,
            first_observed_at=ordered[0].observed_at,
            latest_value=ordered[-1].metric_value,
            latest_observed_at=ordered[-1].observed_at,
            absolute_change=abs(ordered[-1].metric_value - ordered[0].metric_value),
            observation_count=len(ordered),
            signed_change=ordered[-1].metric_value - ordered[0].metric_value,
        )
        for name, items in sorted(grouped.items())
        for ordered in (sorted(items, key=lambda item: item.observed_at),)
    )


class CreatorPerformanceEvidence:
    """Aggregate latest per-content observations as creator-wide distributions.

    Values from different content items are never treated as one longitudinal
    series. The distribution uses each content item's latest observation for a
    metric; the timestamp range and raw observation count remain provenance.
    """

    def __init__(self, repository: CreatorPerformanceEvidenceRepository) -> None:
        self._repository = repository

    async def execute(self, creator_id: UUID) -> tuple[CreatorMetricEvidence, ...]:
        observations = await self._repository.creator_metric_history(creator_id)
        grouped: dict[str, list[CreatorMetricObservation]] = {}
        for observation in observations:
            grouped.setdefault(observation.metric_name, []).append(observation)
        return tuple(
            CreatorMetricEvidence(
                metric_name=name,
                minimum_value=min(item.metric_value for item in latest_per_content),
                median_value=_median(item.metric_value for item in latest_per_content),
                maximum_value=max(item.metric_value for item in latest_per_content),
                earliest_observed_at=ordered[0].observed_at,
                latest_observed_at=ordered[-1].observed_at,
                contributing_content_count=len(latest_per_content),
                observation_count=len(ordered),
            )
            for name, items in sorted(grouped.items())
            for ordered in (sorted(items, key=lambda item: item.observed_at),)
            for latest_per_content in (_latest_per_content(ordered),)
        )


def _latest_per_content(
    observations: list[CreatorMetricObservation],
) -> tuple[CreatorMetricObservation, ...]:
    latest: dict[UUID, CreatorMetricObservation] = {}
    for observation in observations:
        current = latest.get(observation.content_item_id)
        if current is None or observation.observed_at > current.observed_at:
            latest[observation.content_item_id] = observation
    return tuple(latest[content_item_id] for content_item_id in sorted(latest))


def _median(values: Iterable[Decimal]) -> Decimal:
    ordered = sorted(values)
    midpoint = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[midpoint]
    return (ordered[midpoint - 1] + ordered[midpoint]) / Decimal(2)
