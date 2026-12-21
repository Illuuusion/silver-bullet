from collections.abc import Generator
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import get_request_incremental_content_sync
from app.main import app
from app.social.application.incremental_content_sync_requests import (
    IncrementalContentSyncRequestResult,
)
from app.social.application.initial_content_sync_requests import InitialContentSyncRequestError

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
ACCOUNT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")
EVENT_ID = UUID("bda408dd-917f-495d-b7ec-e3f83d6ebad6")


class FakeRequest:
    def __init__(self, result: IncrementalContentSyncRequestResult | Exception) -> None:
        self.result = result

    async def execute(self, _: object) -> IncrementalContentSyncRequestResult:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_request_incremental_content_sync] = lambda: FakeRequest(
        IncrementalContentSyncRequestResult(outbox_event_id=EVENT_ID, social_account_id=ACCOUNT_ID)
    )
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_incremental_api_queues_safe_operation(client: TestClient) -> None:
    response = cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/social-accounts/{ACCOUNT_ID}/content/incremental-sync-async",
            headers={"X-Development-Creator-Id": str(CREATOR_ID)},
            params={"page_size": 25, "max_pages": 3},
        ),
    )
    assert response.status_code == 202
    assert response.json() == {
        "outbox_event_id": str(EVENT_ID),
        "social_account_id": str(ACCOUNT_ID),
        "status": "queued",
    }
    assert all(word not in response.text.lower() for word in ("token", "secret", "oauth"))


@pytest.mark.parametrize("params", ({"page_size": 101}, {"max_pages": 101}, {"page_size": 0}))
def test_incremental_api_validates_bounds(client: TestClient, params: dict[str, int]) -> None:
    response = cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/social-accounts/{ACCOUNT_ID}/content/incremental-sync-async",
            headers={"X-Development-Creator-Id": str(CREATOR_ID)},
            params=params,
        ),
    )
    assert response.status_code == 422


def test_incremental_api_maps_ownership_error() -> None:
    app.dependency_overrides[get_request_incremental_content_sync] = lambda: FakeRequest(
        InitialContentSyncRequestError("social_account_not_owned")
    )
    with TestClient(app) as client:
        response = cast(
            Response,
            client.post(  # pyright: ignore[reportUnknownMemberType]
                f"/api/v1/social-accounts/{ACCOUNT_ID}/content/incremental-sync-async",
                headers={"X-Development-Creator-Id": str(CREATOR_ID)},
            ),
        )
    app.dependency_overrides.clear()
    assert response.status_code == 404
    assert response.json() == {"detail": "Social account not found"}
