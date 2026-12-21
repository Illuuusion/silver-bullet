from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.analytics.metric_horizons import MetricHorizon
from app.workflows.metric_horizon_collection import (
    CollectMetricHorizonActivityInput,
    horizon_checkpoint_time,
    metric_horizon_collection_state,
)
from app.workflows.metric_horizon_collection_activities import MetricHorizonCollectionActivities

PUBLISHED_AT = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("age", "horizon", "expected"),
    [
        (timedelta(hours=1), MetricHorizon.HOURS_24, "future"),
        (timedelta(hours=24, minutes=45), MetricHorizon.HOURS_24, "open"),
        (timedelta(hours=27), MetricHorizon.HOURS_24, "missed"),
        (timedelta(hours=30), MetricHorizon.HOURS_72, "future"),
        (timedelta(hours=77), MetricHorizon.HOURS_72, "open"),
        (timedelta(hours=79), MetricHorizon.HOURS_72, "missed"),
        (timedelta(days=6), MetricHorizon.DAYS_7, "future"),
        (timedelta(days=8), MetricHorizon.DAYS_7, "missed"),
    ],
)
def test_collection_state_uses_canonical_publication_age(
    age: timedelta, horizon: MetricHorizon, expected: str
) -> None:
    assert metric_horizon_collection_state(PUBLISHED_AT, PUBLISHED_AT + age, horizon) == expected


def test_missing_published_at_does_not_schedule_a_horizon() -> None:
    assert (
        metric_horizon_collection_state(None, PUBLISHED_AT, MetricHorizon.HOURS_24)
        == "unavailable"
    )


def test_checkpoint_time_reuses_canonical_horizon_age() -> None:
    assert horizon_checkpoint_time(
        PUBLISHED_AT, MetricHorizon.DAYS_7
    ) == PUBLISHED_AT + timedelta(days=7)


class _Scalars:
    def all(self) -> list[str]:
        return []


class _Session:
    async def __aenter__(self) -> "_Session":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def scalar(self, _: object) -> datetime:
        return PUBLISHED_AT

    async def scalars(self, _: object) -> _Scalars:
        return _Scalars()

    def add(self, _: object) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class _SessionFactory:
    def __call__(self) -> _Session:
        return _Session()


class _MetricsActivity:
    def __init__(self) -> None:
        self.calls = 0

    async def sync_content_metrics(self, _: object) -> object:
        self.calls += 1
        raise AssertionError("provider metrics sync must not be called after the horizon deadline")


@pytest.mark.asyncio
async def test_collection_skips_provider_when_coverage_work_crosses_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.workflows import metric_horizon_collection_activities as activities_module

    deadline = PUBLISHED_AT + timedelta(hours=26)
    clock_values = iter(
        (
            deadline - timedelta(seconds=1),
            deadline + timedelta(seconds=1),
            deadline + timedelta(seconds=1),
        )
    )
    metrics_activity = _MetricsActivity()
    monkeypatch.setattr(activities_module, "SessionLocal", _SessionFactory())
    activity_impl = MetricHorizonCollectionActivities(
        metrics_activity,  # type: ignore[arg-type]
        now=lambda: next(clock_values),
    )

    result = await activity_impl.collect_metric_horizon(
        CollectMetricHorizonActivityInput(
            creator_id=uuid4(),
            content_item_id=uuid4(),
            horizon=MetricHorizon.HOURS_24,
            deadline=deadline,
        )
    )

    assert not result.attempted
    assert result.metrics_persisted == 0
    assert metrics_activity.calls == 0


@pytest.mark.asyncio
async def test_collection_skips_provider_when_claim_crosses_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.workflows import metric_horizon_collection_activities as activities_module

    deadline = PUBLISHED_AT + timedelta(hours=26)
    clock_values = iter((deadline - timedelta(seconds=1),) * 2 + (deadline + timedelta(seconds=1),))
    metrics_activity = _MetricsActivity()
    monkeypatch.setattr(activities_module, "SessionLocal", _SessionFactory())
    activity_impl = MetricHorizonCollectionActivities(
        metrics_activity,  # type: ignore[arg-type]
        now=lambda: next(clock_values),
    )

    async def claimed(_: CollectMetricHorizonActivityInput) -> bool:
        return True

    monkeypatch.setattr(activity_impl, "_claim_attempt", claimed)
    result = await activity_impl.collect_metric_horizon(
        CollectMetricHorizonActivityInput(
            creator_id=uuid4(),
            content_item_id=uuid4(),
            horizon=MetricHorizon.HOURS_24,
            deadline=deadline,
        )
    )

    assert not result.attempted
    assert metrics_activity.calls == 0
