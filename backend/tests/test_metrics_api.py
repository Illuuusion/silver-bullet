from collections.abc import Generator
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import get_sync_content_metrics
from app.main import app
from app.social.application.dtos import MetricSnapshotRecord
from app.social.application.errors import (
    ContentSyncError,
    OAuthProviderError,
    PersistenceConflictError,
)
from app.social.application.metrics_dtos import SyncContentMetricsResult

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")
NOW = datetime(2026, 9, 7, tzinfo=UTC)


class FakeMetricsService:
    def __init__(self, result: SyncContentMetricsResult | Exception) -> None:
        self.result = result

    async def execute(self, data: object) -> SyncContentMetricsResult:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _override(result: SyncContentMetricsResult | Exception):
    return lambda: FakeMetricsService(result)


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_sync_content_metrics] = _override(success())
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_metrics_sync_returns_safe_canonical_summary(client: TestClient) -> None:
    response = cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/content/{CONTENT_ID}/metrics/sync",
            headers={"X-Development-Creator-Id": str(CREATOR_ID)},
        ),
    )
    assert response.status_code == 200
    assert response.json() == {
        "content_item_id": str(CONTENT_ID),
        "observed_at": NOW.isoformat(),
        "metrics_persisted": 2,
        "metric_names": ["views", "reach"],
    }
    assert (
        "token" not in response.text
        and "payload" not in response.text
        and "secret" not in response.text
    )


@pytest.mark.parametrize(
    ("error", "code", "detail"),
    [
        (ContentSyncError("content_item_not_found"), 404, "Content item not found"),
        (
            ContentSyncError("active_connection_not_found"),
            409,
            "Content metrics could not be synchronized",
        ),
        (
            OAuthProviderError("authentication_or_permission_failure"),
            403,
            "Instagram insights request failed",
        ),
        (OAuthProviderError("rate_limited"), 429, "Instagram insights request failed"),
        (OAuthProviderError("network_failure"), 503, "Instagram insights request failed"),
        (PersistenceConflictError("failure"), 409, "Content metrics could not be persisted"),
    ],
)
def test_metrics_sync_maps_safe_errors(error: Exception, code: int, detail: str) -> None:
    app.dependency_overrides[get_sync_content_metrics] = _override(error)
    with TestClient(app) as client:
        response = cast(
            Response,
            client.post(  # pyright: ignore[reportUnknownMemberType]
                f"/api/v1/content/{CONTENT_ID}/metrics/sync",
                headers={"X-Development-Creator-Id": str(CREATOR_ID)},
            ),
        )
    app.dependency_overrides.clear()
    assert response.status_code == code and response.json() == {"detail": detail}
    assert "token" not in response.text and "secret" not in response.text


def success() -> SyncContentMetricsResult:
    return SyncContentMetricsResult(
        content_item_id=CONTENT_ID,
        observed_at=NOW,
        metrics=(
            MetricSnapshotRecord(
                id=UUID("eaafba1a-65da-4431-84c0-82b3b4551d30"),
                content_item_id=CONTENT_ID,
                metric_name="views",
                observed_at=NOW,
            ),
            MetricSnapshotRecord(
                id=UUID("be63f830-cb39-4513-a1a1-04894b32888c"),
                content_item_id=CONTENT_ID,
                metric_name="reach",
                observed_at=NOW,
            ),
        ),
    )
