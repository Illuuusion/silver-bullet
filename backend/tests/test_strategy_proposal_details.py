from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.planning.content_brief_outcome_learnings import ContentBriefOutcomeLearning
from app.planning.strategy_proposals import (
    CreatorStrategyProposal,
    CreatorStrategyProposalDetail,
    CreatorStrategyProposalNotFoundError,
    CreatorStrategyProposalSourceProfileBaseline,
    GetCreatorStrategyProposalDetail,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
PROPOSAL_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
BASELINE_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
LEARNING_ID = UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727")
NOW = datetime(2026, 9, 9, tzinfo=UTC)


class Repository:
    def __init__(self, result: CreatorStrategyProposalDetail | None) -> None:
        self.result = result
        self.calls: list[tuple[UUID, UUID]] = []

    async def get_for_creator(
        self, creator_id: UUID, strategy_proposal_id: UUID
    ) -> CreatorStrategyProposalDetail | None:
        self.calls.append((creator_id, strategy_proposal_id))
        return self.result


@pytest.mark.asyncio
async def test_get_strategy_proposal_detail_returns_owned_metadata_only_lineage() -> None:
    repository = Repository(detail(with_learning=True))

    result = await GetCreatorStrategyProposalDetail(repository).execute(CREATOR_ID, PROPOSAL_ID)

    assert result.strategy_proposal.id == PROPOSAL_ID
    assert result.source_creator_profile_baseline.id == BASELINE_ID
    assert result.source_outcome_learning is not None
    assert result.source_outcome_learning.id == LEARNING_ID
    assert repository.calls == [(CREATOR_ID, PROPOSAL_ID)]


@pytest.mark.asyncio
async def test_get_strategy_proposal_detail_handles_nullable_and_unavailable_lineage() -> None:
    assert (
        await GetCreatorStrategyProposalDetail(Repository(detail(with_learning=False))).execute(
            CREATOR_ID, PROPOSAL_ID
        )
    ).source_outcome_learning is None

    with pytest.raises(CreatorStrategyProposalNotFoundError):
        await GetCreatorStrategyProposalDetail(Repository(None)).execute(CREATOR_ID, PROPOSAL_ID)


def detail(*, with_learning: bool) -> CreatorStrategyProposalDetail:
    return CreatorStrategyProposalDetail(
        strategy_proposal=CreatorStrategyProposal(
            id=PROPOSAL_ID,
            creator_id=CREATOR_ID,
            source_creator_profile_baseline_id=BASELINE_ID,
            source_outcome_learning_id=LEARNING_ID if with_learning else None,
            hypothesis="A specific hook improves retention.",
            recommended_action="Lead with the outcome.",
            created_at=NOW,
        ),
        source_creator_profile_baseline=CreatorStrategyProposalSourceProfileBaseline(
            id=BASELINE_ID, version=3, schema_version="3", created_at=NOW
        ),
        source_outcome_learning=(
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
        ),
    )
