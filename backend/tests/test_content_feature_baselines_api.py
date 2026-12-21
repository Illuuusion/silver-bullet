from collections.abc import Generator
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.analytics.content_feature_baselines import (
    ContentFeatureBaseline,
    ContentFeatureBaselineNotFoundError,
    MediaAnalysisSourceChangedError,
    MediaStructureAnalysisError,
)
from app.api.dependencies import (
    get_build_content_feature_baseline,
    get_latest_content_feature_baseline,
)
from app.infrastructure.ffmpeg_media_intelligence import MediaAnalysisDeadlineExceededError
from app.main import app

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
OTHER_CREATOR_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
NOW = datetime(2026, 9, 8, tzinfo=UTC)


class FakeFeatureBaselineStore:
    def __init__(self) -> None:
        self.baseline: ContentFeatureBaseline | None = None


class FakeBuildService:
    def __init__(self, store: FakeFeatureBaselineStore) -> None:
        self._store = store

    async def execute(self, creator_id: UUID, content_item_id: UUID) -> ContentFeatureBaseline:
        if creator_id != CREATOR_ID or content_item_id != CONTENT_ID:
            raise ContentFeatureBaselineNotFoundError
        self._store.baseline = ContentFeatureBaseline(
            id=CONTENT_ID,
            content_item_id=content_item_id,
            version=1 if self._store.baseline is None else self._store.baseline.version + 1,
            schema_version="1",
            features={
                "schema_version": "1",
                "caption_present": True,
                "caption_length": 4,
                "hashtag_count": 0,
                "mention_count": 0,
                "duration_seconds": str(Decimal("1.250")),
                "published_at_present": True,
            },
            created_at=NOW,
        )
        return self._store.baseline


class FakeLatestService:
    def __init__(self, store: FakeFeatureBaselineStore) -> None:
        self._store = store

    async def execute(
        self, creator_id: UUID, content_item_id: UUID
    ) -> ContentFeatureBaseline | None:
        if creator_id != CREATOR_ID or content_item_id != CONTENT_ID:
            return None
        return self._store.baseline


@pytest.fixture
def client() -> Generator[TestClient]:
    store = FakeFeatureBaselineStore()
    app.dependency_overrides[get_build_content_feature_baseline] = lambda: FakeBuildService(store)
    app.dependency_overrides[get_latest_content_feature_baseline] = lambda: FakeLatestService(store)
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_content_feature_baseline_post_and_latest_get_are_creator_scoped_and_safe(
    client: TestClient,
) -> None:
    created = post(client)
    latest = get(client)
    foreign = get(client, OTHER_CREATOR_ID)
    absent = get(client, CREATOR_ID, UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727"))
    missing = post(client, CREATOR_ID, UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727"))

    assert created.status_code == 201
    assert created.json()["content_item_id"] == str(CONTENT_ID)
    assert created.json()["features"]["duration_seconds"] == "1.250"
    assert latest.status_code == 200
    assert latest.json()["version"] == 1
    assert foreign.status_code == 404
    assert absent.status_code == 404
    assert missing.status_code == 404
    for unsafe in ("token", "secret", "provider", "payload", "temporal"):
        assert unsafe not in created.text
        assert unsafe not in latest.text


def test_content_feature_baseline_media_analysis_failure_is_sanitized(client: TestClient) -> None:
    class FailingBuildService:
        async def execute(self, creator_id: UUID, content_item_id: UUID) -> ContentFeatureBaseline:
            raise MediaStructureAnalysisError("internal ffmpeg details")

    app.dependency_overrides[get_build_content_feature_baseline] = FailingBuildService

    response = post(client)

    assert response.status_code == 502
    assert response.json() == {"detail": "Media analysis failed"}
    assert "ffmpeg" not in response.text


def test_content_feature_baseline_deadline_failure_is_sanitized(client: TestClient) -> None:
    class DeadlineBuildService:
        async def execute(self, creator_id: UUID, content_item_id: UUID) -> ContentFeatureBaseline:
            raise MediaAnalysisDeadlineExceededError("internal command/path details")

    app.dependency_overrides[get_build_content_feature_baseline] = DeadlineBuildService

    response = post(client)

    assert response.status_code == 502
    assert response.json() == {"detail": "Media analysis failed"}
    assert "command" not in response.text


def test_content_feature_baseline_stale_media_source_is_sanitized(client: TestClient) -> None:
    class StaleBuildService:
        async def execute(self, creator_id: UUID, content_item_id: UUID) -> ContentFeatureBaseline:
            raise MediaAnalysisSourceChangedError("opaque/internal/source")

    app.dependency_overrides[get_build_content_feature_baseline] = StaleBuildService

    response = post(client)

    assert response.status_code == 409
    assert response.json() == {"detail": "Media changed during analysis; retry the request"}
    assert "opaque" not in response.text


def post(
    client: TestClient, creator_id: UUID = CREATOR_ID, content_id: UUID = CONTENT_ID
) -> Response:
    return cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/content/{content_id}/feature-baseline",
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )


def get(
    client: TestClient, creator_id: UUID = CREATOR_ID, content_id: UUID = CONTENT_ID
) -> Response:
    return cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/content/{content_id}/feature-baseline",
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )
