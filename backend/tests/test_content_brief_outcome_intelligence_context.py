from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from app.analytics.content_intelligence_context import (
    ContentIntelligenceContext,
    ContentIntelligenceContextNotFoundError,
    TranscriptEvidenceSummary,
    VisualObservationEvidenceSummary,
)
from app.analytics.performance_evidence import MetricEvidence
from app.planning.content_brief_outcome_evidence import (
    ContentBriefOutcomeNotFoundError,
    ContentBriefOutcomeUnavailableError,
)
from app.planning.content_brief_outcome_intelligence_context import (
    GetContentBriefOutcomeIntelligenceContext,
)
from app.planning.content_briefs import ContentBrief

CREATOR_ID = UUID(int=1)
BRIEF_ID = UUID(int=2)
CONTENT_ID = UUID(int=3)
NOW = datetime(2026, 9, 11, tzinfo=UTC)


class Briefs:
    def __init__(self, result: ContentBrief | None) -> None:
        self.result = result
        self.calls: list[tuple[UUID, UUID]] = []

    async def get_for_creator(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBrief | None:
        self.calls.append((creator_id, content_brief_id))
        return self.result


class ContextReader:
    def __init__(self, missing: bool = False) -> None:
        self.missing = missing
        self.calls: list[tuple[UUID, UUID]] = []

    async def execute(self, creator_id: UUID, content_item_id: UUID) -> ContentIntelligenceContext:
        self.calls.append((creator_id, content_item_id))
        if self.missing:
            raise ContentIntelligenceContextNotFoundError
        return ContentIntelligenceContext(
            content_item_id=content_item_id,
            metrics=(
                MetricEvidence("views", Decimal("1"), NOW, Decimal("2"), NOW, Decimal("1"), 2),
            ),
            latest_feature_baseline=None,
            transcript_evidence=TranscriptEvidenceSummary(0, 0, 0, 0, 0),
            visual_observation_evidence=VisualObservationEvidenceSummary(0, 0, {}),
        )


def brief(status: str, published_content_item_id: UUID | None = None) -> ContentBrief:
    return ContentBrief(
        id=BRIEF_ID,
        creator_id=CREATOR_ID,
        source_creator_profile_baseline_id=UUID(int=4),
        status=status,
        objective="Objective",
        concept="Concept",
        hook="Hook",
        intended_content_format="short_video",
        published_content_item_id=published_content_item_id,
        created_at=NOW,
    )


@pytest.mark.asyncio
async def test_published_brief_delegates_to_existing_content_intelligence_context() -> None:
    briefs = Briefs(brief("published", CONTENT_ID))
    context = ContextReader()

    result = await GetContentBriefOutcomeIntelligenceContext(briefs, context).execute(
        CREATOR_ID, BRIEF_ID
    )

    assert briefs.calls == [(CREATOR_ID, BRIEF_ID)]
    assert context.calls == [(CREATOR_ID, CONTENT_ID)]
    assert result.content_brief_id == BRIEF_ID
    assert result.published_content_item_id == CONTENT_ID
    assert result.context.metrics[0].latest_value == Decimal("2")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["draft", "ready"])
async def test_draft_and_ready_briefs_do_not_expose_outcome_intelligence(status: str) -> None:
    briefs = Briefs(brief(status))
    context = ContextReader()

    with pytest.raises(ContentBriefOutcomeUnavailableError):
        await GetContentBriefOutcomeIntelligenceContext(briefs, context).execute(
            CREATOR_ID, BRIEF_ID
        )

    assert briefs.calls == [(CREATOR_ID, BRIEF_ID)]
    assert context.calls == []


@pytest.mark.asyncio
async def test_missing_foreign_or_inconsistent_published_content_is_not_found() -> None:
    with pytest.raises(ContentBriefOutcomeNotFoundError):
        await GetContentBriefOutcomeIntelligenceContext(Briefs(None), ContextReader()).execute(
            CREATOR_ID, BRIEF_ID
        )
    null_reference_briefs = Briefs(brief("published"))
    null_reference_context = ContextReader()
    with pytest.raises(ContentBriefOutcomeNotFoundError):
        await GetContentBriefOutcomeIntelligenceContext(
            null_reference_briefs, null_reference_context
        ).execute(CREATOR_ID, BRIEF_ID)
    assert null_reference_briefs.calls == [(CREATOR_ID, BRIEF_ID)]
    assert null_reference_context.calls == []

    unresolved_content_briefs = Briefs(brief("published", CONTENT_ID))
    unresolved_content_context = ContextReader(missing=True)
    with pytest.raises(ContentBriefOutcomeNotFoundError):
        await GetContentBriefOutcomeIntelligenceContext(
            unresolved_content_briefs, unresolved_content_context
        ).execute(CREATOR_ID, BRIEF_ID)
    assert unresolved_content_context.calls == [(CREATOR_ID, CONTENT_ID)]
