from collections.abc import Generator
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import get_request_content_metrics_sync
from app.main import app
from app.social.application.content_metrics_sync_requests import ContentMetricsSyncRequestResult
from app.social.application.initial_content_sync_requests import InitialContentSyncRequestError

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
ACCOUNT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")
EVENT_ID = UUID("bda408dd-917f-495d-b7ec-e3f83d6ebad6")


class Service:
    def __init__(self, value: ContentMetricsSyncRequestResult | Exception) -> None:
        self.value = value

    async def execute(self, _: object) -> ContentMetricsSyncRequestResult:
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_request_content_metrics_sync] = lambda: Service(
        ContentMetricsSyncRequestResult(outbox_event_id=EVENT_ID, social_account_id=ACCOUNT_ID)
    )
    with TestClient(app) as value:
        yield value
    app.dependency_overrides.clear()


def test_metrics_sync_api_queues_safe_operation(client: TestClient) -> None:
    response = cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/social-accounts/{ACCOUNT_ID}/metrics/sync-async",
            headers={"X-Development-Creator-Id": str(CREATOR_ID)},
            params={"max_items": 50},
        ),
    )
    assert response.status_code == 202
    assert response.json() == {
        "outbox_event_id": str(EVENT_ID),
        "social_account_id": str(ACCOUNT_ID),
        "status": "queued",
    }
    assert all(
        item not in response.text.lower() for item in ("token", "secret", "oauth", "temporal")
    )


@pytest.mark.parametrize("max_items", [0, 51])
def test_metrics_sync_api_rejects_invalid_bounds(client: TestClient, max_items: int) -> None:
    response = cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/social-accounts/{ACCOUNT_ID}/metrics/sync-async",
            headers={"X-Development-Creator-Id": str(CREATOR_ID)},
            params={"max_items": max_items},
        ),
    )
    assert response.status_code == 422


def test_metrics_sync_api_maps_missing_account() -> None:
    app.dependency_overrides[get_request_content_metrics_sync] = lambda: Service(
        InitialContentSyncRequestError("social_account_not_found")
    )
    with TestClient(app) as client:
        response = cast(
            Response,
            client.post(  # pyright: ignore[reportUnknownMemberType]
                f"/api/v1/social-accounts/{ACCOUNT_ID}/metrics/sync-async",
                headers={"X-Development-Creator-Id": str(CREATOR_ID)},
            ),
        )
    app.dependency_overrides.clear()
    assert response.status_code == 404
