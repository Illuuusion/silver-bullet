from collections.abc import Generator
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import get_list_strategy_proposal_content_briefs
from app.main import app
from app.planning.strategy_proposals import (
    CreatorStrategyProposalNotFoundError,
    StrategyProposalContentBrief,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
FOREIGN_CREATOR_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
PROPOSAL_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
EMPTY_PROPOSAL_ID = UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727")
BRIEF_ID = UUID("d1172f8e-2cbf-47a2-a327-03c1b1114ff7")
BASELINE_ID = UUID("9e8a7c81-cc1c-407f-b63f-607fa7a1e653")
NOW = datetime(2026, 9, 10, tzinfo=UTC)


class FakeList:
    async def execute(
        self,
        creator_id: UUID,
        strategy_proposal_id: UUID,
        limit: int = 25,
    ) -> tuple[StrategyProposalContentBrief, ...]:
        if creator_id != CREATOR_ID or strategy_proposal_id not in {PROPOSAL_ID, EMPTY_PROPOSAL_ID}:
            raise CreatorStrategyProposalNotFoundError
        if strategy_proposal_id == EMPTY_PROPOSAL_ID:
            return ()
        return (brief(),)[:limit]


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_list_strategy_proposal_content_briefs] = lambda: FakeList()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_execution_feed_returns_only_safe_linked_brief_fields(client: TestClient) -> None:
    response = request(client)

    assert response.status_code == 200
    assert response.json() == [
        {
            "id": str(BRIEF_ID),
            "status": "ready",
            "source_creator_profile_baseline_id": str(BASELINE_ID),
            "source_outcome_learning_id": None,
            "source_strategy_proposal_id": str(PROPOSAL_ID),
            "published_content_item_id": None,
            "created_at": "2026-09-10T00:00:00Z",
        }
    ]
    for unsafe in (
        "objective",
        "concept",
        "hook",
        "hypothesis",
        "recommended_action",
        "evidence",
        "provider",
        "token",
        "payload",
        "score",
    ):
        assert unsafe not in response.text


def test_execution_feed_handles_empty_missing_foreign_and_invalid_limits(
    client: TestClient,
) -> None:
    assert request(client, strategy_proposal_id=EMPTY_PROPOSAL_ID).json() == []
    assert (
        request(
            client,
            strategy_proposal_id=UUID("44444444-4444-4444-4444-444444444444"),
        ).status_code
        == 404
    )
    assert request(client, creator_id=FOREIGN_CREATOR_ID).status_code == 404
    assert request(client, limit=0).status_code == 422
    assert request(client, limit=101).status_code == 422


def request(
    client: TestClient,
    creator_id: UUID = CREATOR_ID,
    strategy_proposal_id: UUID = PROPOSAL_ID,
    limit: int | None = None,
) -> Response:
    path = f"/api/v1/creator/strategy-proposals/{strategy_proposal_id}/content-briefs"
    if limit is not None:
        path = f"{path}?limit={limit}"
    return cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            path,
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )


def brief() -> StrategyProposalContentBrief:
    return StrategyProposalContentBrief(
        id=BRIEF_ID,
        status="ready",
        source_creator_profile_baseline_id=BASELINE_ID,
        source_outcome_learning_id=None,
        source_strategy_proposal_id=PROPOSAL_ID,
        published_content_item_id=None,
        created_at=NOW,
    )
