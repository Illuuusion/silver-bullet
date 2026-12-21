from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from app.analytics.performance_evidence import (
    ContentPerformanceEvidence,
    ContentPerformanceEvidenceNotFoundError,
    CreatorMetricObservation,
    CreatorPerformanceEvidence,
    MetricObservation,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
NOW = datetime(2026, 9, 8, tzinfo=UTC)


class FakeEvidenceRepository:
    def __init__(self, observations: tuple[MetricObservation, ...] | None) -> None:
        self.observations = observations

    async def metric_history(
        self, creator_id: UUID, content_item_id: UUID
    ) -> tuple[MetricObservation, ...] | None:
        assert creator_id == CREATOR_ID
        assert content_item_id == CONTENT_ID
        return self.observations


class FakeCreatorEvidenceRepository:
    def __init__(self, observations: tuple[CreatorMetricObservation, ...]) -> None:
        self.observations = observations

    async def creator_metric_history(
        self, creator_id: UUID
    ) -> tuple[CreatorMetricObservation, ...]:
        assert creator_id == CREATOR_ID
        return self.observations


@pytest.mark.asyncio
async def test_evidence_uses_first_latest_and_exact_decimal_change() -> None:
    service = ContentPerformanceEvidence(
        FakeEvidenceRepository(
            (
                MetricObservation("views", Decimal("10.125"), NOW),
                MetricObservation("reach", Decimal("5"), NOW - timedelta(hours=1)),
                MetricObservation("views", Decimal("12.875"), NOW + timedelta(hours=1)),
                MetricObservation("reach", Decimal("8"), NOW),
            )
        )
    )

    result = await service.execute(CREATOR_ID, CONTENT_ID)

    assert [item.metric_name for item in result] == ["reach", "views"]
    reach, views = result
    assert reach.first_value == Decimal("5")
    assert reach.first_observed_at == NOW - timedelta(hours=1)
    assert reach.latest_value == Decimal("8")
    assert reach.latest_observed_at == NOW
    assert reach.absolute_change == Decimal("3")
    assert reach.observation_count == 2
    assert views.first_value == Decimal("10.125")
    assert views.latest_value == Decimal("12.875")
    assert views.absolute_change == Decimal("2.750")
    assert views.observation_count == 2


@pytest.mark.asyncio
async def test_owned_content_with_no_history_returns_empty_evidence() -> None:
    service = ContentPerformanceEvidence(FakeEvidenceRepository(()))

    result = await service.execute(CREATOR_ID, CONTENT_ID)

    assert result == ()


@pytest.mark.asyncio
async def test_content_evidence_preserves_signed_change_for_declining_metric() -> None:
    service = ContentPerformanceEvidence(
        FakeEvidenceRepository(
            (
                MetricObservation("views", Decimal("12.875"), NOW),
                MetricObservation("views", Decimal("10.125"), NOW + timedelta(hours=1)),
            )
        )
    )

    result = await service.execute(CREATOR_ID, CONTENT_ID)

    assert result[0].absolute_change == Decimal("2.750")
    assert result[0].signed_change == Decimal("-2.750")


@pytest.mark.asyncio
async def test_absent_or_unowned_content_raises_safe_not_found() -> None:
    service = ContentPerformanceEvidence(FakeEvidenceRepository(None))

    with pytest.raises(ContentPerformanceEvidenceNotFoundError):
        await service.execute(CREATOR_ID, CONTENT_ID)


@pytest.mark.asyncio
async def test_creator_evidence_is_latest_per_content_not_cross_content_delta() -> None:
    first_content_id = UUID("00000000-0000-0000-0000-000000000001")
    second_content_id = UUID("00000000-0000-0000-0000-000000000002")
    service = CreatorPerformanceEvidence(
        FakeCreatorEvidenceRepository(
            (
                CreatorMetricObservation(second_content_id, "views", Decimal("15.125"), NOW),
                CreatorMetricObservation(first_content_id, "views", Decimal("10.125"), NOW),
                CreatorMetricObservation(
                    second_content_id,
                    "views",
                    Decimal("17.875"),
                    NOW + timedelta(hours=1),
                ),
                CreatorMetricObservation(first_content_id, "reach", Decimal("8"), NOW),
            )
        )
    )

    result = await service.execute(CREATOR_ID)

    assert [item.metric_name for item in result] == ["reach", "views"]
    views = result[1]
    assert views.minimum_value == Decimal("10.125")
    assert views.median_value == Decimal("14")
    assert views.maximum_value == Decimal("17.875")
    assert views.earliest_observed_at == NOW
    assert views.latest_observed_at == NOW + timedelta(hours=1)
    assert views.contributing_content_count == 2
    assert views.observation_count == 3


@pytest.mark.asyncio
async def test_creator_evidence_never_treats_two_content_items_as_one_longitudinal_series() -> None:
    first_content_id = UUID("00000000-0000-0000-0000-000000000001")
    second_content_id = UUID("00000000-0000-0000-0000-000000000002")
    result = await CreatorPerformanceEvidence(
        FakeCreatorEvidenceRepository(
            (
                CreatorMetricObservation(first_content_id, "views", Decimal("10000"), NOW),
                CreatorMetricObservation(second_content_id, "views", Decimal("80000"), NOW),
            )
        )
    ).execute(CREATOR_ID)

    views = result[0]
    assert views.minimum_value == Decimal("10000")
    assert views.median_value == Decimal("45000")
    assert views.maximum_value == Decimal("80000")
    assert not hasattr(views, "absolute_change")


@pytest.mark.asyncio
async def test_creator_distribution_is_independent_of_content_id_and_input_order() -> None:
    content_a = UUID("00000000-0000-0000-0000-0000000000ff")
    content_b = UUID("00000000-0000-0000-0000-000000000001")
    observations = (
        CreatorMetricObservation(content_a, "views", Decimal("10000"), NOW),
        CreatorMetricObservation(content_b, "views", Decimal("80000"), NOW),
    )
    first = await CreatorPerformanceEvidence(FakeCreatorEvidenceRepository(observations)).execute(
        CREATOR_ID
    )
    second = await CreatorPerformanceEvidence(
        FakeCreatorEvidenceRepository(tuple(reversed(observations)))
    ).execute(CREATOR_ID)

    assert first == second


@pytest.mark.asyncio
async def test_creator_evidence_is_empty_without_canonical_snapshots() -> None:
    result = await CreatorPerformanceEvidence(FakeCreatorEvidenceRepository(())).execute(CREATOR_ID)

    assert result == ()
