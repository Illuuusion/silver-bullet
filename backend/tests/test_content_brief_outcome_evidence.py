from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from app.analytics.performance_evidence import (
    ContentPerformanceEvidenceNotFoundError,
    MetricEvidence,
)
from app.planning.content_brief_outcome_evidence import (
    ContentBriefOutcomeNotFoundError,
    ContentBriefOutcomeUnavailableError,
    GetContentBriefOutcomeEvidence,
)
from app.planning.content_briefs import ContentBrief

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
BRIEF_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
CONTENT_ITEM_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
NOW = datetime(2026, 9, 9, tzinfo=UTC)


class FakeBriefs:
    def __init__(self, brief: ContentBrief | None) -> None:
        self.brief = brief

    async def get_for_creator(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBrief | None:
        assert creator_id == CREATOR_ID
        assert content_brief_id == BRIEF_ID
        return self.brief


class FakeEvidence:
    def __init__(
        self,
        metrics: tuple[MetricEvidence, ...] = (),
        missing: bool = False,
    ) -> None:
        self.metrics = metrics
        self.missing = missing

    async def execute(self, creator_id: UUID, content_item_id: UUID) -> tuple[MetricEvidence, ...]:
        assert creator_id == CREATOR_ID
        assert content_item_id == CONTENT_ITEM_ID
        if self.missing:
            raise ContentPerformanceEvidenceNotFoundError
        return self.metrics


def brief(status: str, published_content_item_id: UUID | None = None) -> ContentBrief:
    return ContentBrief(
        id=BRIEF_ID,
        creator_id=CREATOR_ID,
        source_creator_profile_baseline_id=UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727"),
        status=status,
        objective="Objective",
        concept="Concept",
        hook="Hook",
        intended_content_format="short_video",
        published_content_item_id=published_content_item_id,
        created_at=NOW,
    )


@pytest.mark.asyncio
async def test_published_brief_composes_existing_canonical_metric_evidence() -> None:
    metrics = (
        MetricEvidence(
            metric_name="views",
            first_value=Decimal("12.500"),
            first_observed_at=NOW,
            latest_value=Decimal("10.250"),
            latest_observed_at=NOW,
            absolute_change=Decimal("2.250"),
            observation_count=2,
        ),
    )

    result = await GetContentBriefOutcomeEvidence(
        FakeBriefs(brief("published", CONTENT_ITEM_ID)), FakeEvidence(metrics)
    ).execute(CREATOR_ID, BRIEF_ID)

    assert result.content_brief_id == BRIEF_ID
    assert result.published_content_item_id == CONTENT_ITEM_ID
    assert result.metrics == metrics


@pytest.mark.asyncio
@pytest.mark.parametrize("brief_status", ["draft", "ready"])
async def test_unpublished_brief_has_no_outcome_yet(brief_status: str) -> None:
    with pytest.raises(ContentBriefOutcomeUnavailableError):
        await GetContentBriefOutcomeEvidence(
            FakeBriefs(brief(brief_status)), FakeEvidence()
        ).execute(CREATOR_ID, BRIEF_ID)


@pytest.mark.asyncio
async def test_missing_or_inconsistent_owned_content_is_not_found() -> None:
    with pytest.raises(ContentBriefOutcomeNotFoundError):
        await GetContentBriefOutcomeEvidence(FakeBriefs(None), FakeEvidence()).execute(
            CREATOR_ID, BRIEF_ID
        )
    with pytest.raises(ContentBriefOutcomeNotFoundError):
        await GetContentBriefOutcomeEvidence(
            FakeBriefs(brief("published", CONTENT_ITEM_ID)), FakeEvidence(missing=True)
        ).execute(CREATOR_ID, BRIEF_ID)


@pytest.mark.asyncio
async def test_published_brief_with_no_snapshots_has_a_valid_empty_outcome() -> None:
    result = await GetContentBriefOutcomeEvidence(
        FakeBriefs(brief("published", CONTENT_ITEM_ID)), FakeEvidence()
    ).execute(CREATOR_ID, BRIEF_ID)

    assert result.metrics == ()
