from collections.abc import Generator
from typing import Any, cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import get_generate_strategy_draft
from app.main import app
from app.planning.strategy_drafts import (
    StrategyDraftInvalidEvidenceReferenceError,
    StrategyDraftInvalidSuccessMetricError,
    StrategyDraftPolicyViolationError,
    StrategyDraftProviderError,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
PROPOSAL_ID = UUID("be63f830-cb39-4513-a1d5-6c8a778bf727")


class _FailingGenerate:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def execute(self, creator_id: UUID, strategy_proposal_id: UUID) -> None:
        raise self._error


@pytest.fixture
def client() -> Generator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.mark.parametrize(
    ("error", "detail"),
    (
        (
            StrategyDraftInvalidEvidenceReferenceError(),
            "Strategy draft generation returned invalid evidence",
        ),
        (
            StrategyDraftInvalidSuccessMetricError(),
            "Strategy draft generation returned invalid success metrics",
        ),
        (
            StrategyDraftPolicyViolationError(),
            "Strategy draft generation violated evidence-discipline rules",
        ),
        (StrategyDraftProviderError(), "Strategy draft provider is unavailable"),
    ),
)
def test_generation_maps_safe_failure_categories(
    client: TestClient, caplog: pytest.LogCaptureFixture, error: Exception, detail: str
) -> None:
    if isinstance(error, StrategyDraftPolicyViolationError):
        error = StrategyDraftPolicyViolationError("rule", 1, "experiment", "generated model prose")
    app.dependency_overrides[get_generate_strategy_draft] = lambda: _FailingGenerate(error)
    response = cast(
        Response,
        cast(Any, client).post(
            f"/api/v1/creator/strategy-proposals/{PROPOSAL_ID}/drafts",
            headers={"X-Development-Creator-Id": str(CREATOR_ID)},
        ),
    )
    assert response.status_code == (503 if isinstance(error, StrategyDraftProviderError) else 502)
    assert response.json() == {"detail": detail}
    assert "reasoning" not in response.text
    if isinstance(error, StrategyDraftPolicyViolationError):
        assert "rule=" in caplog.text and "direction_index=1" in caplog.text
        assert "generated model prose" not in caplog.text
