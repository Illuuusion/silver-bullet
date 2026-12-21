from collections.abc import Generator
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import get_content_brief_planning_context
from app.main import app
from app.planning.content_brief_outcome_learnings import ContentBriefOutcomeLearning
from app.planning.content_brief_planning_context import (
    ContentBriefPlanningContext,
    ContentBriefSourceProfileBaseline,
    ContentBriefSourceStrategyProposal,
)
from app.planning.content_briefs import ContentBrief, ContentBriefNotFoundError

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
FOREIGN_CREATOR_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
BRIEF_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
BASELINE_ID = UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727")
LEARNING_ID = UUID("d1172f8e-2cbf-47a2-a327-03c1b1114ff7")
PROPOSAL_ID = UUID("9b11830d-7d01-4b7f-8072-6cbf0a2a034d")
NOW = datetime(2026, 9, 9, tzinfo=UTC)


class FakePlanningContextService:
    async def execute(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
    ) -> ContentBriefPlanningContext:
        if creator_id != CREATOR_ID or content_brief_id != BRIEF_ID:
            raise ContentBriefNotFoundError
        return context(with_learning=True, with_proposal=True)


class NullableLearningService:
    async def execute(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
    ) -> ContentBriefPlanningContext:
        if creator_id != CREATOR_ID or content_brief_id != BRIEF_ID:
            raise ContentBriefNotFoundError
        return context(with_learning=False, with_proposal=False)


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_content_brief_planning_context] = (
        lambda: FakePlanningContextService()
    )
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_planning_context_returns_only_safe_owned_provenance(client: TestClient) -> None:
    response = request(client)
    foreign = request(client, creator_id=FOREIGN_CREATOR_ID)
    missing = request(client, content_brief_id=UUID("44444444-4444-4444-4444-444444444444"))

    assert response.status_code == 200
    body = response.json()
    assert body["content_brief"]["id"] == str(BRIEF_ID)
    assert body["source_creator_profile_baseline"] == {
        "id": str(BASELINE_ID),
        "version": 2,
        "schema_version": "2",
        "created_at": "2026-09-09T00:00:00Z",
    }
    assert body["source_outcome_learning"]["id"] == str(LEARNING_ID)
    assert body["source_outcome_learning"]["what_worked"] == "Keep the hook concise."
    assert body["source_strategy_proposal"] == {
        "id": str(PROPOSAL_ID),
        "source_creator_profile_baseline_id": str(BASELINE_ID),
        "source_outcome_learning_id": str(LEARNING_ID),
        "hypothesis": "A direct opening improves retention.",
        "recommended_action": "Open with the result.",
        "created_at": "2026-09-09T00:00:00Z",
    }
    assert foreign.status_code == 404
    assert missing.status_code == 404
    for unsafe in ("token", "secret", "payload", "provider", "vault", "evidence", "score"):
        assert unsafe not in response.text


def test_planning_context_exposes_nullable_learning(client: TestClient) -> None:
    app.dependency_overrides[get_content_brief_planning_context] = lambda: NullableLearningService()

    assert request(client).json()["source_outcome_learning"] is None
    assert request(client).json()["source_strategy_proposal"] is None


def request(
    client: TestClient,
    creator_id: UUID = CREATOR_ID,
    content_brief_id: UUID = BRIEF_ID,
) -> Response:
    return cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/creator/content-briefs/{content_brief_id}/planning-context",
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )


def context(*, with_learning: bool, with_proposal: bool) -> ContentBriefPlanningContext:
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
            version=2,
            schema_version="2",
            created_at=NOW,
        ),
        source_outcome_learning=(
            ContentBriefOutcomeLearning(
                id=LEARNING_ID,
                creator_id=CREATOR_ID,
                content_brief_id=UUID("55555555-5555-5555-5555-555555555555"),
                outcome_snapshot_id=UUID("66666666-6666-6666-6666-666666666666"),
                what_worked="Keep the hook concise.",
                what_to_change="Move the example earlier.",
                created_at=NOW,
            )
            if with_learning
            else None
        ),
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
