from collections.abc import Generator
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.analytics.content_intelligence_context import (
    ContentIntelligenceContext,
    TranscriptEvidenceSummary,
    VisualObservationEvidenceSummary,
)
from app.analytics.performance_evidence import MetricEvidence
from app.api.dependencies import get_content_brief_outcome_intelligence_context
from app.main import app
from app.planning.content_brief_outcome_evidence import (
    ContentBriefOutcomeNotFoundError,
    ContentBriefOutcomeUnavailableError,
)
from app.planning.content_brief_outcome_intelligence_context import (
    ContentBriefOutcomeIntelligenceContext,
)

CREATOR_ID = UUID(int=1)
BRIEF_ID, EMPTY_BRIEF_ID, INCONSISTENT_BRIEF_ID = UUID(int=2), UUID(int=3), UUID(int=97)
CONTENT_ID, EMPTY_CONTENT_ID = UUID(int=4), UUID(int=5)
NOW = datetime(2026, 9, 11, tzinfo=UTC)


class Service:
    async def execute(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBriefOutcomeIntelligenceContext:
        if creator_id != CREATOR_ID or content_brief_id in {UUID(int=99), INCONSISTENT_BRIEF_ID}:
            raise ContentBriefOutcomeNotFoundError
        if content_brief_id == UUID(int=98):
            raise ContentBriefOutcomeUnavailableError
        if content_brief_id == EMPTY_BRIEF_ID:
            return ContentBriefOutcomeIntelligenceContext(
                EMPTY_BRIEF_ID,
                EMPTY_CONTENT_ID,
                ContentIntelligenceContext(
                    EMPTY_CONTENT_ID,
                    (),
                    None,
                    TranscriptEvidenceSummary(0, 0, 0, 0, 0),
                    VisualObservationEvidenceSummary(0, 0, {}),
                ),
            )
        return ContentBriefOutcomeIntelligenceContext(
            BRIEF_ID,
            CONTENT_ID,
            ContentIntelligenceContext(
                CONTENT_ID,
                (MetricEvidence("views", Decimal("10"), NOW, Decimal("13"), NOW, Decimal("3"), 2),),
                None,
                TranscriptEvidenceSummary(2, 12, 8, 3, 4),
                VisualObservationEvidenceSummary(3, 2, {"cut": 1, "scene": 2}),
            ),
        )


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_content_brief_outcome_intelligence_context] = lambda: Service()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_outcome_intelligence_context_api_is_safe_and_scoped(client: TestClient) -> None:
    response = request(client, BRIEF_ID)

    assert response.status_code == 200
    assert response.json() == {
        "content_brief_id": str(BRIEF_ID),
        "published_content_item_id": str(CONTENT_ID),
        "metrics": [
            {
                "metric_name": "views",
                "first_value": "10",
                "first_observed_at": "2026-09-11T00:00:00Z",
                "latest_value": "13",
                "latest_observed_at": "2026-09-11T00:00:00Z",
                "absolute_change": "3",
                "observation_count": 2,
            }
        ],
        "latest_feature_baseline": None,
        "transcript_evidence": {
            "included_transcript_count": 2,
            "character_count_total": 12,
            "non_whitespace_character_count_total": 8,
            "line_count_total": 3,
            "whitespace_delimited_token_count_total": 4,
        },
        "visual_observation_evidence": {
            "included_observation_count": 3,
            "contributing_media_asset_count": 2,
            "observation_kind_counts": {"cut": 1, "scene": 2},
        },
    }
    for unsafe in (
        '"text":',
        '"observation":',
        "provider",
        "payload",
        "storage_key",
        '"token":',
        "credential",
        "vault",
        "orm",
        "score",
        "recommendation",
    ):
        assert unsafe not in response.text
    assert request(client, BRIEF_ID, UUID(int=8)).status_code == 404
    assert request(client, UUID(int=99)).status_code == 404
    assert request(client, UUID(int=98)).status_code == 409


def test_outcome_intelligence_context_api_preserves_stable_empty_sections(
    client: TestClient,
) -> None:
    response = request(client, EMPTY_BRIEF_ID)

    assert response.status_code == 200
    assert response.json()["metrics"] == []
    assert response.json()["latest_feature_baseline"] is None
    assert response.json()["transcript_evidence"] == {
        "included_transcript_count": 0,
        "character_count_total": 0,
        "non_whitespace_character_count_total": 0,
        "line_count_total": 0,
        "whitespace_delimited_token_count_total": 0,
    }
    assert response.json()["visual_observation_evidence"] == {
        "included_observation_count": 0,
        "contributing_media_asset_count": 0,
        "observation_kind_counts": {},
    }


def test_published_brief_without_content_reference_is_not_found(client: TestClient) -> None:
    assert request(client, INCONSISTENT_BRIEF_ID).status_code == 404


def request(
    client: TestClient,
    content_brief_id: UUID,
    creator_id: UUID = CREATOR_ID,
) -> Response:
    return cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/creator/content-briefs/{content_brief_id}/outcome-intelligence-context",
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )
