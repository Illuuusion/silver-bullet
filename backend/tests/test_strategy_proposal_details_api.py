from collections.abc import Generator
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.analytics.strategic_signals import (
    StrategicSignal,
    StrategicSignalBand,
    StrategicSignalCategory,
    StrategicSignalCode,
)
from app.api.dependencies import get_creator_strategy_proposal_detail
from app.main import app
from app.planning.content_brief_outcome_learnings import ContentBriefOutcomeLearning
from app.planning.strategy_proposals import (
    CreatorStrategyProposal,
    CreatorStrategyProposalDetail,
    CreatorStrategyProposalNotFoundError,
    CreatorStrategyProposalSourceProfileBaseline,
    StrategyProposalEvidence,
    StrategyProposalSourceProfileEvidence,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
FOREIGN_CREATOR_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
PROPOSAL_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
BASELINE_ID = UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727")
LEARNING_ID = UUID("d1172f8e-2cbf-47a2-a327-03c1b1114ff7")
NOW = datetime(2026, 9, 9, tzinfo=UTC)


class DetailService:
    def __init__(
        self, with_learning: bool, evidence: StrategyProposalEvidence | None = None
    ) -> None:
        self._with_learning = with_learning
        self._evidence = evidence

    async def execute(
        self, creator_id: UUID, strategy_proposal_id: UUID
    ) -> CreatorStrategyProposalDetail:
        if creator_id != CREATOR_ID or strategy_proposal_id != PROPOSAL_ID:
            raise CreatorStrategyProposalNotFoundError
        return detail(self._with_learning, evidence=self._evidence)


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_creator_strategy_proposal_detail] = lambda: DetailService(True)
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_strategy_proposal_detail_api_returns_safe_owned_provenance(client: TestClient) -> None:
    response = request(client)
    foreign = request(client, creator_id=FOREIGN_CREATOR_ID)
    missing = request(client, proposal_id=UUID("44444444-4444-4444-4444-444444444444"))

    assert response.status_code == 200
    body = response.json()
    assert body["strategy_proposal"]["id"] == str(PROPOSAL_ID)
    assert body["source_creator_profile_baseline"] == {
        "id": str(BASELINE_ID),
        "version": 3,
        "schema_version": "3",
        "created_at": "2026-09-09T00:00:00Z",
    }
    assert body["source_outcome_learning"]["id"] == str(LEARNING_ID)
    assert foreign.status_code == 404
    assert missing.status_code == 404
    for unsafe in ("creator_id", "token", "secret", "payload", "provider", "vault"):
        assert unsafe not in response.text


def test_strategy_proposal_detail_api_exposes_nullable_learning(client: TestClient) -> None:
    app.dependency_overrides[get_creator_strategy_proposal_detail] = lambda: DetailService(False)

    assert request(client).json()["source_outcome_learning"] is None


def test_strategy_proposal_detail_api_exposes_typed_nullable_evidence(client: TestClient) -> None:
    evidence = StrategyProposalEvidence(
        schema_version="2",
        source_creator_profile_baseline=StrategyProposalSourceProfileEvidence(
            id=BASELINE_ID,
            version=3,
            schema_version="3",
            created_at=NOW,
        ),
        strategic_signals=(
            StrategicSignal(
                code=StrategicSignalCode.OUTCOME_LEARNING_AVAILABILITY,
                category=StrategicSignalCategory.EVIDENCE_AVAILABILITY,
                band=StrategicSignalBand.SPARSE,
                value=Decimal("1"),
                reference_count=1,
                source_profile_id=BASELINE_ID,
                source_profile_version=3,
            ),
        ),
    )
    app.dependency_overrides[get_creator_strategy_proposal_detail] = lambda: DetailService(
        True, evidence
    )

    assert request(client).json()["strategy_proposal"]["evidence"] == evidence.model_dump(
        mode="json"
    )


def request(
    client: TestClient,
    creator_id: UUID = CREATOR_ID,
    proposal_id: UUID = PROPOSAL_ID,
) -> Response:
    return cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/creator/strategy-proposals/{proposal_id}",
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )


def detail(
    with_learning: bool, evidence: StrategyProposalEvidence | None = None
) -> CreatorStrategyProposalDetail:
    return CreatorStrategyProposalDetail(
        strategy_proposal=CreatorStrategyProposal(
            id=PROPOSAL_ID,
            creator_id=CREATOR_ID,
            source_creator_profile_baseline_id=BASELINE_ID,
            source_outcome_learning_id=LEARNING_ID if with_learning else None,
            hypothesis="A specific hook improves retention.",
            recommended_action="Lead with the outcome.",
            created_at=NOW,
            evidence=evidence,
        ),
        source_creator_profile_baseline=CreatorStrategyProposalSourceProfileBaseline(
            id=BASELINE_ID, version=3, schema_version="3", created_at=NOW
        ),
        source_outcome_learning=(
            ContentBriefOutcomeLearning(
                id=LEARNING_ID,
                creator_id=CREATOR_ID,
                content_brief_id=UUID("55555555-5555-5555-5555-555555555555"),
                outcome_snapshot_id=UUID("66666666-6666-6666-6666-666666666666"),
                what_worked="A concise hook worked.",
                what_to_change="Show the result earlier.",
                created_at=NOW,
            )
            if with_learning
            else None
        ),
    )
