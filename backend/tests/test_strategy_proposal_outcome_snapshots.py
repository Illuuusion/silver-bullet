from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from app.analytics.performance_evidence import MetricEvidence
from app.planning.content_brief_outcome_snapshots import ContentBriefOutcomeSnapshot
from app.planning.strategy_proposals import (
    CreatorStrategyProposalNotFoundError,
    CreatorStrategyProposalValidationError,
    ListStrategyProposalOutcomeSnapshots,
    StrategyProposalOutcomeSnapshot,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
PROPOSAL_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
BRIEF_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
CONTENT_ID = UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727")
NOW = datetime(2026, 9, 10, tzinfo=UTC)


class Repository:
    def __init__(self, result: tuple[StrategyProposalOutcomeSnapshot, ...] | None) -> None:
        self.result = result
        self.calls: list[tuple[UUID, UUID, int]] = []

    async def list_for_creator(
        self, creator_id: UUID, strategy_proposal_id: UUID, limit: int
    ) -> tuple[StrategyProposalOutcomeSnapshot, ...] | None:
        self.calls.append((creator_id, strategy_proposal_id, limit))
        return self.result


@pytest.mark.asyncio
async def test_lists_owned_latest_snapshots_in_repository_order() -> None:
    outcomes = (outcome(UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"), 2),)
    repository = Repository(outcomes)

    result = await ListStrategyProposalOutcomeSnapshots(repository).execute(CREATOR_ID, PROPOSAL_ID)

    assert result == outcomes
    assert repository.calls == [(CREATOR_ID, PROPOSAL_ID, 25)]


@pytest.mark.asyncio
async def test_maps_missing_proposal_and_preserves_empty_collection() -> None:
    assert (
        await ListStrategyProposalOutcomeSnapshots(Repository(())).execute(CREATOR_ID, PROPOSAL_ID)
        == ()
    )
    with pytest.raises(CreatorStrategyProposalNotFoundError):
        await ListStrategyProposalOutcomeSnapshots(Repository(None)).execute(
            CREATOR_ID, PROPOSAL_ID
        )


@pytest.mark.asyncio
async def test_validates_bounds_before_querying_repository() -> None:
    repository = Repository(())
    service = ListStrategyProposalOutcomeSnapshots(repository)

    for limit in (0, 101):
        with pytest.raises(CreatorStrategyProposalValidationError):
            await service.execute(CREATOR_ID, PROPOSAL_ID, limit)

    assert repository.calls == []


def outcome(snapshot_id: UUID, version: int) -> StrategyProposalOutcomeSnapshot:
    return StrategyProposalOutcomeSnapshot(
        content_brief_id=BRIEF_ID,
        snapshot=ContentBriefOutcomeSnapshot(
            id=snapshot_id,
            creator_id=CREATOR_ID,
            content_brief_id=BRIEF_ID,
            published_content_item_id=CONTENT_ID,
            version=version,
            schema_version="1",
            created_at=NOW,
            metrics=(
                MetricEvidence("views", Decimal("1"), NOW, Decimal("2"), NOW, Decimal("1"), 2),
            ),
        ),
    )
