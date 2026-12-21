from collections.abc import Generator
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.analytics.performance_evidence import MetricEvidence
from app.api.dependencies import get_content_brief_outcome_evidence
from app.main import app
from app.planning.content_brief_outcome_evidence import (
    ContentBriefOutcomeEvidence,
    ContentBriefOutcomeNotFoundError,
    ContentBriefOutcomeUnavailableError,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
OTHER_CREATOR_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
BRIEF_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
CONTENT_ITEM_ID = UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727")
NOW = datetime(2026, 9, 9, tzinfo=UTC)


class FakeOutcomeService:
    async def execute(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBriefOutcomeEvidence:
        if creator_id != CREATOR_ID or content_brief_id != BRIEF_ID:
            raise ContentBriefOutcomeNotFoundError
        return ContentBriefOutcomeEvidence(
            content_brief_id=BRIEF_ID,
            published_content_item_id=CONTENT_ITEM_ID,
            metrics=(
                MetricEvidence(
                    metric_name="views",
                    first_value=Decimal("12.500"),
                    first_observed_at=NOW,
                    latest_value=Decimal("10.250"),
                    latest_observed_at=NOW,
                    absolute_change=Decimal("2.250"),
                    observation_count=2,
                ),
            ),
        )


class FakePendingOutcomeService:
    async def execute(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBriefOutcomeEvidence:
        raise ContentBriefOutcomeUnavailableError


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_content_brief_outcome_evidence] = lambda: FakeOutcomeService()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_published_content_brief_outcome_is_decimal_safe_and_secret_free(
    client: TestClient,
) -> None:
    response = request(client)

    assert response.status_code == 200
    assert response.json() == {
        "content_brief_id": str(BRIEF_ID),
        "published_content_item_id": str(CONTENT_ITEM_ID),
        "metrics": [
            {
                "metric_name": "views",
                "first_value": "12.500",
                "first_observed_at": "2026-09-09T00:00:00Z",
                "latest_value": "10.250",
                "latest_observed_at": "2026-09-09T00:00:00Z",
                "absolute_change": "2.250",
                "observation_count": 2,
            }
        ],
    }
    for unsafe in ("token", "secret", "payload", "provider", "evidence", "profile"):
        assert unsafe not in response.text


def test_content_brief_outcome_maps_missing_and_foreign_briefs_to_not_found(
    client: TestClient,
) -> None:
    missing = request(client, content_brief_id=UUID("d1172f8e-2cbf-47a2-a327-03c1b1114ff7"))
    foreign = request(client, creator_id=OTHER_CREATOR_ID)

    assert missing.status_code == 404
    assert foreign.status_code == 404
    assert missing.json() == {"detail": "Content brief not found"}


def test_content_brief_outcome_returns_conflict_while_performance_is_pending(
    client: TestClient,
) -> None:
    app.dependency_overrides[get_content_brief_outcome_evidence] = (
        lambda: FakePendingOutcomeService()
    )

    response = request(client)

    assert response.status_code == 409
    assert response.json() == {"detail": "Content brief has no published outcome"}


def request(
    client: TestClient,
    creator_id: UUID = CREATOR_ID,
    content_brief_id: UUID = BRIEF_ID,
) -> Response:
    return cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/creator/content-briefs/{content_brief_id}/outcome-evidence",
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )
