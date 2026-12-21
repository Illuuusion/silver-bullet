from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.planning.strategy_proposals import (
    CreatorStrategyProposalNotFoundError,
    CreatorStrategyProposalValidationError,
    ListStrategyProposalContentBriefs,
    StrategyProposalContentBrief,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
PROPOSAL_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
NOW = datetime(2026, 9, 10, tzinfo=UTC)


class Repository:
    def __init__(self, result: tuple[StrategyProposalContentBrief, ...] | None) -> None:
        self.result = result
        self.calls: list[tuple[UUID, UUID, int]] = []

    async def list_for_creator(
        self,
        creator_id: UUID,
        strategy_proposal_id: UUID,
        limit: int,
    ) -> tuple[StrategyProposalContentBrief, ...] | None:
        self.calls.append((creator_id, strategy_proposal_id, limit))
        return self.result


@pytest.mark.asyncio
async def test_lists_owned_proposal_briefs_in_repository_order() -> None:
    briefs = (
        brief(UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")),
        brief(UUID("11111111-1111-1111-1111-111111111111")),
    )
    repository = Repository(briefs)

    result = await ListStrategyProposalContentBriefs(repository).execute(CREATOR_ID, PROPOSAL_ID)

    assert result == briefs
    assert repository.calls == [(CREATOR_ID, PROPOSAL_ID, 25)]


@pytest.mark.asyncio
async def test_returns_empty_owned_proposal_and_maps_missing_proposal() -> None:
    empty = await ListStrategyProposalContentBriefs(Repository(())).execute(
        CREATOR_ID,
        PROPOSAL_ID,
    )
    assert empty == ()
    with pytest.raises(CreatorStrategyProposalNotFoundError):
        await ListStrategyProposalContentBriefs(Repository(None)).execute(CREATOR_ID, PROPOSAL_ID)


@pytest.mark.asyncio
async def test_validates_bounds_before_repository_call() -> None:
    repository = Repository(())
    service = ListStrategyProposalContentBriefs(repository)

    for limit in (0, 101):
        with pytest.raises(CreatorStrategyProposalValidationError):
            await service.execute(CREATOR_ID, PROPOSAL_ID, limit)

    assert repository.calls == []


def brief(brief_id: UUID) -> StrategyProposalContentBrief:
    return StrategyProposalContentBrief(
        id=brief_id,
        status="draft",
        source_creator_profile_baseline_id=UUID("eaafba1a-65da-4431-84c0-82b3b4551d30"),
        source_outcome_learning_id=None,
        source_strategy_proposal_id=PROPOSAL_ID,
        published_content_item_id=None,
        created_at=NOW,
    )
