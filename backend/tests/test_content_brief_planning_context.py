from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.planning.content_brief_outcome_learnings import ContentBriefOutcomeLearning
from app.planning.content_brief_planning_context import (
    ContentBriefPlanningContext,
    ContentBriefSourceProfileBaseline,
    ContentBriefSourceStrategyProposal,
    GetContentBriefPlanningContext,
)
from app.planning.content_briefs import ContentBrief, ContentBriefNotFoundError

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
BRIEF_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
BASELINE_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
LEARNING_ID = UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727")
PROPOSAL_ID = UUID("9b11830d-7d01-4b7f-8072-6cbf0a2a034d")
NOW = datetime(2026, 9, 9, tzinfo=UTC)


class FakeRepository:
    def __init__(self, context: ContentBriefPlanningContext | None) -> None:
        self.context = context
        self.calls: list[tuple[UUID, UUID]] = []

    async def get_for_creator(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
    ) -> ContentBriefPlanningContext | None:
        self.calls.append((creator_id, content_brief_id))
        return self.context


@pytest.mark.asyncio
async def test_get_planning_context_returns_owned_brief_baseline_learning_and_proposal() -> None:
    repository = FakeRepository(context(with_learning=True, with_proposal=True))

    result = await GetContentBriefPlanningContext(repository).execute(CREATOR_ID, BRIEF_ID)

    assert result.content_brief.id == BRIEF_ID
    assert result.source_creator_profile_baseline == ContentBriefSourceProfileBaseline(
        id=BASELINE_ID,
        version=3,
        schema_version="2",
        created_at=NOW,
    )
    assert result.source_outcome_learning is not None
    assert result.source_outcome_learning.id == LEARNING_ID
    assert result.source_strategy_proposal == ContentBriefSourceStrategyProposal(
        id=PROPOSAL_ID,
        source_creator_profile_baseline_id=BASELINE_ID,
        source_outcome_learning_id=LEARNING_ID,
        hypothesis="A direct opening improves retention.",
        recommended_action="Open with the result.",
        created_at=NOW,
    )
    assert repository.calls == [(CREATOR_ID, BRIEF_ID)]


@pytest.mark.asyncio
async def test_get_planning_context_preserves_nullable_learning_and_maps_unavailable_lineage(
) -> None:
    assert (
        await GetContentBriefPlanningContext(
            FakeRepository(context(with_learning=False, with_proposal=False))
        ).execute(
            CREATOR_ID,
            BRIEF_ID,
        )
    ).source_outcome_learning is None
    assert (
        await GetContentBriefPlanningContext(
            FakeRepository(context(with_learning=False, with_proposal=False))
        ).execute(CREATOR_ID, BRIEF_ID)
    ).source_strategy_proposal is None

    for unavailable_context in (None,):
        with pytest.raises(ContentBriefNotFoundError):
            await GetContentBriefPlanningContext(FakeRepository(unavailable_context)).execute(
                CREATOR_ID,
                BRIEF_ID,
            )


def context(*, with_learning: bool, with_proposal: bool) -> ContentBriefPlanningContext:
    learning = (
        ContentBriefOutcomeLearning(
            id=LEARNING_ID,
            creator_id=CREATOR_ID,
            content_brief_id=UUID("44444444-4444-4444-4444-444444444444"),
            outcome_snapshot_id=UUID("55555555-5555-5555-5555-555555555555"),
            what_worked="A concise hook worked.",
            what_to_change="Show the result earlier.",
            created_at=NOW,
        )
        if with_learning
        else None
    )
    return ContentBriefPlanningContext(
        content_brief=ContentBrief(
            id=BRIEF_ID,
            creator_id=CREATOR_ID,
            source_creator_profile_baseline_id=BASELINE_ID,
            source_outcome_learning_id=LEARNING_ID if with_learning else None,
            source_strategy_proposal_id=PROPOSAL_ID if with_proposal else None,
            status="draft",
            objective="Objective",
            concept="Concept",
            hook="Hook",
            intended_content_format="short_video",
            published_content_item_id=None,
            created_at=NOW,
        ),
        source_creator_profile_baseline=ContentBriefSourceProfileBaseline(
            id=BASELINE_ID,
            version=3,
            schema_version="2",
            created_at=NOW,
        ),
        source_outcome_learning=learning,
        source_strategy_proposal=(
            ContentBriefSourceStrategyProposal(
                id=PROPOSAL_ID,
                source_creator_profile_baseline_id=BASELINE_ID,
                source_outcome_learning_id=LEARNING_ID,
                hypothesis="A direct opening improves retention.",
                recommended_action="Open with the result.",
                created_at=NOW,
            )
            if with_proposal
            else None
        ),
    )
