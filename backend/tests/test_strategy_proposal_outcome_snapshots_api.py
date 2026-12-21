from collections.abc import Generator
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.analytics.performance_evidence import MetricEvidence
from app.api.dependencies import get_list_strategy_proposal_outcome_snapshots
from app.main import app
from app.planning.content_brief_outcome_snapshots import ContentBriefOutcomeSnapshot
from app.planning.strategy_proposals import (
    CreatorStrategyProposalNotFoundError,
    StrategyProposalOutcomeSnapshot,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
FOREIGN_CREATOR_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
PROPOSAL_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
EMPTY_PROPOSAL_ID = UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727")
BRIEF_ID = UUID("d1172f8e-2cbf-47a2-a327-03c1b1114ff7")
CONTENT_ID = UUID("9e8a7c81-cc1c-407f-b63f-607fa7a1e653")
SNAPSHOT_ID = UUID("44444444-4444-4444-4444-444444444444")
NOW = datetime(2026, 9, 10, tzinfo=UTC)


class FakeList:
    async def execute(
        self, creator_id: UUID, strategy_proposal_id: UUID, limit: int = 25
    ) -> tuple[StrategyProposalOutcomeSnapshot, ...]:
        if creator_id != CREATOR_ID or strategy_proposal_id not in {PROPOSAL_ID, EMPTY_PROPOSAL_ID}:
            raise CreatorStrategyProposalNotFoundError
        return () if strategy_proposal_id == EMPTY_PROPOSAL_ID else (outcome(),)[:limit]


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_list_strategy_proposal_outcome_snapshots] = lambda: FakeList()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_outcome_feed_returns_safe_snapshot_metadata_and_metrics(client: TestClient) -> None:
    response = request(client)

    assert response.status_code == 200
    assert response.json() == [
        {
            "content_brief_id": str(BRIEF_ID),
            "published_content_item_id": str(CONTENT_ID),
            "id": str(SNAPSHOT_ID),
            "version": 2,
            "schema_version": "1",
            "created_at": "2026-09-10T00:00:00Z",
            "metrics": [
                {
                    "metric_name": "views",
                    "first_value": "1",
                    "first_observed_at": "2026-09-10T00:00:00Z",
                    "latest_value": "2",
                    "latest_observed_at": "2026-09-10T00:00:00Z",
                    "absolute_change": "1",
                    "observation_count": 2,
                }
            ],
        }
    ]
    for unsafe in ("evidence", "payload", "provider", "token", "vault", "score", "workflow"):
        assert unsafe not in response.text


def test_outcome_feed_handles_empty_missing_foreign_and_invalid_limits(client: TestClient) -> None:
    assert request(client, strategy_proposal_id=EMPTY_PROPOSAL_ID).json() == []
    assert (
        request(
            client, strategy_proposal_id=UUID("55555555-5555-5555-5555-555555555555")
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
    path = f"/api/v1/creator/strategy-proposals/{strategy_proposal_id}/outcome-snapshots"
    if limit is not None:
        path = f"{path}?limit={limit}"
    return cast(Response, client.get(path, headers={"X-Development-Creator-Id": str(creator_id)}))  # pyright: ignore[reportUnknownMemberType]


def outcome() -> StrategyProposalOutcomeSnapshot:
    return StrategyProposalOutcomeSnapshot(
        BRIEF_ID,
        ContentBriefOutcomeSnapshot(
            id=SNAPSHOT_ID,
            creator_id=CREATOR_ID,
            content_brief_id=BRIEF_ID,
            published_content_item_id=CONTENT_ID,
            version=2,
            schema_version="1",
            created_at=NOW,
            metrics=(
                MetricEvidence("views", Decimal("1"), NOW, Decimal("2"), NOW, Decimal("1"), 2),
            ),
        ),
    )
