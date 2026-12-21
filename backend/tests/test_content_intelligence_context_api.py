from collections.abc import Generator
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.analytics.content_feature_baselines import ContentFeatureBaseline
from app.analytics.content_intelligence_context import (
    ContentIntelligenceContext,
    ContentIntelligenceContextNotFoundError,
    TranscriptEvidenceSummary,
    VisualObservationEvidenceSummary,
)
from app.analytics.performance_evidence import MetricEvidence
from app.api.dependencies import get_content_intelligence_context
from app.main import app

CREATOR_ID = UUID(int=1)
CONTENT_ID, EMPTY_CONTENT_ID = UUID(int=2), UUID(int=3)
NOW = datetime(2026, 9, 11, tzinfo=UTC)


class Service:
    async def execute(self, creator_id: UUID, content_item_id: UUID) -> ContentIntelligenceContext:
        if creator_id != CREATOR_ID or content_item_id not in {CONTENT_ID, EMPTY_CONTENT_ID}:
            raise ContentIntelligenceContextNotFoundError
        if content_item_id == EMPTY_CONTENT_ID:
            return ContentIntelligenceContext(
                content_item_id,
                (),
                None,
                TranscriptEvidenceSummary(0, 0, 0, 0, 0),
                VisualObservationEvidenceSummary(0, 0, {}),
            )
        return ContentIntelligenceContext(
            CONTENT_ID,
            (MetricEvidence("views", Decimal("10"), NOW, Decimal("13"), NOW, Decimal("3"), 2),),
            ContentFeatureBaseline(
                UUID(int=4),
                CONTENT_ID,
                1,
                "1",
                {
                    "schema_version": "1",
                    "caption_present": True,
                    "caption_length": 2,
                    "hashtag_count": 0,
                    "mention_count": 0,
                    "duration_seconds": None,
                    "published_at_present": True,
                    "transcript_present": False,
                    "transcript_count": 0,
                    "transcript_character_count_total": 0,
                    "transcript_non_whitespace_character_count_total": 0,
                    "transcript_line_count_total": 0,
                    "transcript_whitespace_delimited_token_count_total": 0,
                    "visual_evidence_present": False,
                    "visual_observation_count": 0,
                    "visual_contributing_media_asset_count": 0,
                    "visual_observation_kind_count": 0,
                },
                NOW,
            ),
            TranscriptEvidenceSummary(2, 12, 8, 3, 4),
            VisualObservationEvidenceSummary(3, 2, {"cut": 1, "scene": 2}),
        )


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_content_intelligence_context] = lambda: Service()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_content_intelligence_context_api_is_safe_and_scoped(client: TestClient) -> None:
    headers = {"X-Development-Creator-Id": str(CREATOR_ID)}
    response = cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/content/{CONTENT_ID}/intelligence-context", headers=headers
        ),
    )

    assert response.status_code == 200
    assert response.json() == {
        "content_item_id": str(CONTENT_ID),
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
        "latest_feature_baseline": {
            "id": str(UUID(int=4)),
            "version": 1,
            "schema_version": "1",
            "features": {
                "schema_version": "1",
                "caption_present": True,
                "caption_length": 2,
                "hashtag_count": 0,
                "mention_count": 0,
                "duration_seconds": None,
                "published_at_present": True,
                "transcript_present": False,
                "transcript_count": 0,
                "transcript_character_count_total": 0,
                "transcript_non_whitespace_character_count_total": 0,
                "transcript_line_count_total": 0,
                "transcript_whitespace_delimited_token_count_total": 0,
                "visual_evidence_present": False,
                "visual_observation_count": 0,
                "visual_contributing_media_asset_count": 0,
                "visual_observation_kind_count": 0,
            },
            "created_at": "2026-09-11T00:00:00Z",
        },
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
    assert (
        cast(  # pyright: ignore[reportUnknownMemberType]
            Response,
            client.get(  # pyright: ignore[reportUnknownMemberType]
                f"/api/v1/content/{CONTENT_ID}/intelligence-context",
                headers={"X-Development-Creator-Id": str(UUID(int=99))},
            ),
        ).status_code
        == 404
    )
    assert (
        cast(  # pyright: ignore[reportUnknownMemberType]
            Response,
            client.get(  # pyright: ignore[reportUnknownMemberType]
                f"/api/v1/content/{UUID(int=99)}/intelligence-context", headers=headers
            ),
        ).status_code
        == 404
    )


def test_content_intelligence_context_api_returns_stable_empty_sections(client: TestClient) -> None:
    response = cast(  # pyright: ignore[reportUnknownMemberType]
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/content/{EMPTY_CONTENT_ID}/intelligence-context",
            headers={"X-Development-Creator-Id": str(CREATOR_ID)},
        ),
    )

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
