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
from app.api.dependencies import (
    get_create_creator_strategy_proposal,
    get_list_creator_strategy_proposals,
)
from app.main import app
from app.planning.strategy_proposals import (
    CreateCreatorStrategyProposalInput,
    CreatorStrategyProposal,
    CreatorStrategyProposalNotFoundError,
    CreatorStrategyProposalValidationError,
    StrategyProposalEvidence,
    StrategyProposalSourceProfileEvidence,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
FOREIGN_CREATOR_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
BASELINE_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
LEARNING_ID = UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727")
NOW = datetime(2026, 9, 9, tzinfo=UTC)


class FakeCreate:
    async def execute(
        self, creator_id: UUID, data: CreateCreatorStrategyProposalInput
    ) -> CreatorStrategyProposal:
        if creator_id != CREATOR_ID or data.source_creator_profile_baseline_id != BASELINE_ID:
            raise CreatorStrategyProposalNotFoundError
        if not data.hypothesis.strip() or not data.recommended_action.strip():
            raise CreatorStrategyProposalValidationError
        return proposal(data.source_outcome_learning_id)


class FakeList:
    async def execute(
        self, creator_id: UUID, limit: int = 25
    ) -> tuple[CreatorStrategyProposal, ...]:
        if creator_id != CREATOR_ID:
            return ()
        return (proposal(LEARNING_ID), proposal())[:limit]


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_create_creator_strategy_proposal] = lambda: FakeCreate()
    app.dependency_overrides[get_list_creator_strategy_proposals] = lambda: FakeList()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_strategy_proposal_api_creates_lists_and_exposes_safe_fields(client: TestClient) -> None:
    created = request(client, "post")
    listed = request(client, "get")

    assert created.status_code == 201
    assert created.json() == response(proposal())
    assert listed.status_code == 200
    assert listed.json() == [response(proposal(LEARNING_ID)), response(proposal())]
    for unsafe in ("creator_id", "token", "secret", "payload", "provider", "vault"):
        assert unsafe not in created.text
        assert unsafe not in listed.text


def test_strategy_proposal_api_handles_empty_sources_validation_and_isolation(
    client: TestClient,
) -> None:
    assert request(client, "get", creator_id=FOREIGN_CREATOR_ID).json() == []
    assert request(client, "post", creator_id=FOREIGN_CREATOR_ID).status_code == 404
    assert request(client, "post", request_body={**body(), "hypothesis": ""}).status_code == 422
    assert (
        request(
            client, "post", request_body={**body(), "recommended_action": "x" * 1001}
        ).status_code
        == 422
    )
    assert request(client, "get", limit=0).status_code == 422
    assert request(client, "get", limit=101).status_code == 422


def test_strategy_proposal_api_exposes_typed_evidence_and_openapi_contract(
    client: TestClient,
) -> None:
    evidence = proposal_evidence()

    class EvidenceCreate(FakeCreate):
        async def execute(
            self, creator_id: UUID, data: CreateCreatorStrategyProposalInput
        ) -> CreatorStrategyProposal:
            return proposal(data.source_outcome_learning_id, evidence=evidence)

    class EvidenceList(FakeList):
        async def execute(
            self, creator_id: UUID, limit: int = 25
        ) -> tuple[CreatorStrategyProposal, ...]:
            return (proposal(evidence=evidence),) if creator_id == CREATOR_ID else ()

    app.dependency_overrides[get_create_creator_strategy_proposal] = lambda: EvidenceCreate()
    app.dependency_overrides[get_list_creator_strategy_proposals] = lambda: EvidenceList()
    expected = evidence.model_dump(mode="json")

    assert request(client, "post").json()["evidence"] == expected
    assert request(client, "get").json()[0]["evidence"] == expected

    schema = app.openapi()["components"]["schemas"]
    response = schema["StrategyProposalResponse"]
    evidence_schema = schema["StrategyProposalEvidence"]
    assert response["properties"]["evidence"]["anyOf"] == [
        {"$ref": "#/components/schemas/StrategyProposalEvidence"},
        {"type": "null"},
    ]
    assert evidence_schema["additionalProperties"] is False
    assert set(evidence_schema["properties"]) == {
        "schema_version",
        "source_creator_profile_baseline",
        "metrics",
        "metric_distributions",
        "content_feature_evidence",
        "content_understanding_evidence",
        "outcome_learning_evidence",
        "strategic_signals",
    }
    assert all(
        forbidden not in str(evidence_schema)
        for forbidden in (
            "transcript",
            "visual",
            "provider",
            "payload",
            "storage",
            "credential",
            "token",
            "vault",
            "orm",
            "score",
            "recommendation",
            "ai",
        )
    )
    assert schema["StrategicSignal"]["additionalProperties"] is False
    assert set(schema["StrategicSignal"]["properties"]) == {
        "code",
        "category",
        "band",
        "value",
        "reference_count",
        "source_profile_id",
        "source_profile_version",
        "feature_performance",
    }
    assert schema["StrategicSignalFeaturePerformanceEvidence"]["additionalProperties"] is False


def request(
    client: TestClient,
    method: str,
    creator_id: UUID = CREATOR_ID,
    request_body: dict[str, str | None] | None = None,
    limit: int | None = None,
) -> Response:
    path = "/api/v1/creator/strategy-proposals"
    if limit is not None:
        path = f"{path}?limit={limit}"
    headers = {"X-Development-Creator-Id": str(creator_id)}
    if method == "post":
        return cast(
            Response,
            client.post(  # pyright: ignore[reportUnknownMemberType]
                path, headers=headers, json=body() if request_body is None else request_body
            ),
        )
    return cast(Response, client.get(path, headers=headers))  # pyright: ignore[reportUnknownMemberType]


def body() -> dict[str, str | None]:
    return {
        "source_creator_profile_baseline_id": str(BASELINE_ID),
        "source_outcome_learning_id": None,
        "hypothesis": "Specific hooks improve retention.",
        "recommended_action": "Lead with the creator outcome.",
    }


def response(item: CreatorStrategyProposal) -> dict[str, object]:
    return {
        "id": str(item.id),
        "source_creator_profile_baseline_id": str(item.source_creator_profile_baseline_id),
        "source_outcome_learning_id": (
            str(item.source_outcome_learning_id) if item.source_outcome_learning_id else None
        ),
        "hypothesis": item.hypothesis,
        "recommended_action": item.recommended_action,
        "evidence": item.evidence,
        "created_at": item.created_at.isoformat().replace("+00:00", "Z"),
    }


def proposal(
    source_outcome_learning_id: UUID | None = None,
    evidence: StrategyProposalEvidence | None = None,
) -> CreatorStrategyProposal:
    return CreatorStrategyProposal(
        id=UUID("d1172f8e-2cbf-47a2-a327-03c1b1114ff7"),
        creator_id=CREATOR_ID,
        source_creator_profile_baseline_id=BASELINE_ID,
        source_outcome_learning_id=source_outcome_learning_id,
        hypothesis="Specific hooks improve retention.",
        recommended_action="Lead with the creator outcome.",
        created_at=NOW,
        evidence=evidence,
    )


def proposal_evidence() -> StrategyProposalEvidence:
    return StrategyProposalEvidence(
        schema_version="2",
        source_creator_profile_baseline=StrategyProposalSourceProfileEvidence(
            id=BASELINE_ID,
            version=6,
            schema_version="6",
            created_at=NOW,
        ),
        strategic_signals=(
            StrategicSignal(
                code=StrategicSignalCode.FEATURE_BASELINE_COVERAGE,
                category=StrategicSignalCategory.EVIDENCE_COVERAGE,
                band=StrategicSignalBand.STRONG,
                value=Decimal("1"),
                reference_count=1,
                source_profile_id=BASELINE_ID,
                source_profile_version=6,
            ),
        ),
    )
