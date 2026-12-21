from collections.abc import Generator
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.analytics.creator_profile_baselines import (
    CreatorProfileBaseline,
    CreatorProfileBaselineNotFoundError,
)
from app.analytics.performance_evidence import (
    ContentPerformanceEvidenceNotFoundError,
    CreatorMetricEvidence,
    MetricEvidence,
)
from app.api.dependencies import (
    get_build_creator_profile_baseline,
    get_content_performance_evidence,
    get_creator_performance_evidence,
    get_latest_creator_profile_baseline,
)
from app.main import app

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
NOW = datetime(2026, 9, 8, tzinfo=UTC)


class FakeEvidenceService:
    def __init__(self, missing: bool = False) -> None:
        self.missing = missing

    async def execute(self, creator_id: UUID, content_item_id: UUID) -> tuple[MetricEvidence, ...]:
        if self.missing or creator_id != CREATOR_ID or content_item_id != CONTENT_ID:
            raise ContentPerformanceEvidenceNotFoundError
        return (
            MetricEvidence(
                metric_name="views",
                first_value=Decimal("10.125"),
                first_observed_at=NOW,
                latest_value=Decimal("12.875"),
                latest_observed_at=NOW,
                absolute_change=Decimal("2.750"),
                observation_count=2,
                signed_change=Decimal("2.750"),
            ),
        )


class FakeCreatorEvidenceService:
    async def execute(self, creator_id: UUID) -> tuple[CreatorMetricEvidence, ...]:
        if creator_id != CREATOR_ID:
            return ()
        return (
            CreatorMetricEvidence(
                metric_name="views",
                minimum_value=Decimal("10.125"),
                median_value=Decimal("11.5"),
                maximum_value=Decimal("12.875"),
                earliest_observed_at=NOW,
                latest_observed_at=NOW,
                contributing_content_count=2,
                observation_count=3,
            ),
        )


class FakeProfileStore:
    def __init__(self) -> None:
        self.baseline = CreatorProfileBaseline(
            id=CONTENT_ID,
            creator_id=CREATOR_ID,
            version=1,
            schema_version="1",
            evidence={"schema_version": "1", "metrics": []},
            created_at=NOW,
        )


class FakeLatestProfileService:
    def __init__(self, store: FakeProfileStore) -> None:
        self._store = store

    async def execute(self, creator_id: UUID) -> CreatorProfileBaseline | None:
        if creator_id != CREATOR_ID:
            return None
        return self._store.baseline


class FakeBuildProfileService:
    def __init__(self, store: FakeProfileStore) -> None:
        self._store = store

    async def execute(self, creator_id: UUID) -> CreatorProfileBaseline:
        if creator_id != CREATOR_ID:
            raise CreatorProfileBaselineNotFoundError
        self._store.baseline = CreatorProfileBaseline(
            id=CONTENT_ID,
            creator_id=CREATOR_ID,
            version=2,
            schema_version="6",
            evidence={
                "schema_version": "6",
                "metrics": [],
                "content_feature_evidence": {
                    "content_items_covered": 0,
                    "caption_present_content_count": 0,
                    "caption_characters_total": 0,
                    "hashtag_total": 0,
                    "mention_total": 0,
                    "duration_present_content_count": 0,
                    "published_at_present_content_count": 0,
                    "sources": [],
                },
                "content_understanding_evidence": {
                    "creator_owned_content_item_count": 0,
                    "content_items_with_feature_baseline_count": 0,
                    "content_items_with_schema_v2_feature_evidence_count": 0,
                    "content_items_considered_count": 0,
                    "transcript_evidence_content_count": 0,
                    "transcript_evidence_content_ratio": None,
                    "visual_evidence_content_count": 0,
                    "visual_evidence_content_ratio": None,
                    "median_transcript_count": None,
                    "median_transcript_character_count_total": None,
                    "median_transcript_non_whitespace_character_count_total": None,
                    "median_transcript_line_count_total": None,
                    "median_transcript_whitespace_delimited_token_count_total": None,
                    "median_visual_observation_count": None,
                    "median_visual_contributing_media_asset_count": None,
                    "median_visual_observation_kind_count": None,
                },
                "outcome_learning_evidence": {"total_count": 0, "latest": []},
                "transcript_evidence": {
                    "included_transcript_count": 1,
                    "character_count_total": 6,
                    "non_whitespace_character_count_total": 5,
                    "line_count_total": 2,
                    "whitespace_delimited_token_count_total": 2,
                    "newest_sources": [
                        {
                            "transcript_id": str(CONTENT_ID),
                            "media_asset_id": str(CONTENT_ID),
                            "language": "en",
                            "sha256": "a" * 64,
                            "created_at": NOW.isoformat(),
                        }
                    ],
                },
                "visual_observation_evidence": {
                    "included_observation_count": 0,
                    "contributing_media_asset_count": 0,
                    "observation_kind_counts": {},
                    "newest_sources": [],
                },
            },
            created_at=NOW,
        )
        return self._store.baseline


@pytest.fixture
def client() -> Generator[TestClient]:
    store = FakeProfileStore()
    app.dependency_overrides[get_content_performance_evidence] = lambda: FakeEvidenceService()
    app.dependency_overrides[get_creator_performance_evidence] = lambda: (
        FakeCreatorEvidenceService()
    )
    app.dependency_overrides[get_latest_creator_profile_baseline] = lambda: (
        FakeLatestProfileService(store)
    )
    app.dependency_overrides[get_build_creator_profile_baseline] = lambda: FakeBuildProfileService(
        store
    )
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_performance_evidence_returns_safe_decimal_evidence(client: TestClient) -> None:
    response = request(client, CONTENT_ID)

    assert response.status_code == 200
    assert response.json() == {
        "content_item_id": str(CONTENT_ID),
        "metrics": [
            {
                "metric_name": "views",
                "first_value": "10.125",
                "first_observed_at": "2026-09-08T00:00:00Z",
                "latest_value": "12.875",
                "latest_observed_at": "2026-09-08T00:00:00Z",
                "absolute_change": "2.750",
                "observation_count": 2,
                "signed_change": "2.750",
            }
        ],
    }
    assert "payload" not in response.text
    assert "token" not in response.text
    assert "secret" not in response.text


def test_performance_evidence_maps_missing_and_unowned_content_to_not_found(
    client: TestClient,
) -> None:
    missing = request(client, UUID("be63f830-cb39-4513-a1a1-04894b32888c"))
    unowned = request(
        client,
        CONTENT_ID,
        creator_id=UUID("be63f830-cb39-4513-a1a1-04894b32888c"),
    )

    assert missing.status_code == 404
    assert unowned.status_code == 404
    assert missing.json() == {"detail": "Content item not found"}


def test_creator_performance_evidence_is_safe_and_creator_scoped(client: TestClient) -> None:
    response = creator_request(client)
    other_creator_response = creator_request(client, UUID("be63f830-cb39-4513-a1a1-04894b32888c"))

    assert response.status_code == 200
    assert response.json()["metrics"][0]["metric_name"] == "views"
    assert response.json()["metrics"][0]["minimum_value"] == "10.125"
    assert response.json()["metrics"][0]["median_value"] == "11.5"
    assert "absolute_change" not in response.json()["metrics"][0]
    assert response.json()["metrics"][0]["contributing_content_count"] == 2
    assert other_creator_response.status_code == 200
    assert other_creator_response.json() == {"metrics": []}
    assert "payload" not in response.text
    assert "token" not in response.text
    assert "provider" not in response.text


def test_latest_profile_baseline_is_creator_scoped_and_safe(client: TestClient) -> None:
    response = profile_request(client)
    other_creator_response = profile_request(client, UUID("be63f830-cb39-4513-a1a1-04894b32888c"))

    assert response.status_code == 200
    assert response.json()["version"] == 1
    assert response.json()["evidence"] == {"schema_version": "1", "metrics": []}
    assert other_creator_response.status_code == 404
    assert "token" not in response.text
    assert "payload" not in response.text
    assert "provider" not in response.text


def test_create_profile_baseline_returns_created_artifact_and_updates_latest(
    client: TestClient,
) -> None:
    v1 = profile_request(client)
    created = profile_create_request(client)
    latest = profile_request(client)
    foreign = profile_create_request(client, UUID("be63f830-cb39-4513-a1a1-04894b32888c"))

    assert created.status_code == 201
    assert created.json()["version"] == 2
    assert created.json()["schema_version"] == "6"
    assert created.json()["evidence"]["content_feature_evidence"]["sources"] == []
    assert created.json()["evidence"]["content_understanding_evidence"] == {
        "creator_owned_content_item_count": 0,
        "content_items_with_feature_baseline_count": 0,
        "content_items_with_schema_v2_feature_evidence_count": 0,
        "content_items_considered_count": 0,
        "transcript_evidence_content_count": 0,
        "transcript_evidence_content_ratio": None,
        "visual_evidence_content_count": 0,
        "visual_evidence_content_ratio": None,
        "median_transcript_count": None,
        "median_transcript_character_count_total": None,
        "median_transcript_non_whitespace_character_count_total": None,
        "median_transcript_line_count_total": None,
        "median_transcript_whitespace_delimited_token_count_total": None,
        "median_visual_observation_count": None,
        "median_visual_contributing_media_asset_count": None,
        "median_visual_observation_kind_count": None,
    }
    assert created.json()["evidence"]["outcome_learning_evidence"] == {
        "total_count": 0,
        "latest": [],
    }
    assert created.json()["evidence"]["transcript_evidence"] == {
        "included_transcript_count": 1,
        "character_count_total": 6,
        "non_whitespace_character_count_total": 5,
        "line_count_total": 2,
        "whitespace_delimited_token_count_total": 2,
        "newest_sources": [
            {
                "transcript_id": str(CONTENT_ID),
                "media_asset_id": str(CONTENT_ID),
                "language": "en",
                "sha256": "a" * 64,
                "created_at": NOW.isoformat(),
            }
        ],
    }
    assert created.json()["evidence"]["visual_observation_evidence"] == {
        "included_observation_count": 0,
        "contributing_media_asset_count": 0,
        "observation_kind_counts": {},
        "newest_sources": [],
    }
    assert v1.json()["schema_version"] == "1"
    assert latest.status_code == 200
    assert latest.json()["version"] == 2
    assert foreign.status_code == 404
    assert "provider_payload" not in created.text
    assert "storage_key" not in created.text
    assert "credential" not in created.text
    assert "vault" not in created.text
    assert "orm" not in created.text
    assert "transcript_text" not in created.text


def request(client: TestClient, content_id: UUID, creator_id: UUID = CREATOR_ID) -> Response:
    return cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/content/{content_id}/performance-evidence",
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )


def creator_request(client: TestClient, creator_id: UUID = CREATOR_ID) -> Response:
    return cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            "/api/v1/creator/performance-evidence",
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )


def profile_request(client: TestClient, creator_id: UUID = CREATOR_ID) -> Response:
    return cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            "/api/v1/creator/profile-baseline",
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )


def profile_create_request(client: TestClient, creator_id: UUID = CREATOR_ID) -> Response:
    return cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            "/api/v1/creator/profile-baseline",
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )
