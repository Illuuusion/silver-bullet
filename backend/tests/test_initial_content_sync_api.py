from __future__ import annotations

import ast
from collections.abc import Callable, Generator
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import get_request_initial_content_sync
from app.main import app
from app.social.application.initial_content_sync_requests import (
    InitialContentSyncRequestError,
    InitialContentSyncRequestResult,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
SOCIAL_ACCOUNT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")
OUTBOX_EVENT_ID = UUID("bda408dd-917f-495d-b7ec-e3f83d6ebad6")


class FakeInitialContentSyncRequest:
    def __init__(self, result: InitialContentSyncRequestResult | Exception) -> None:
        self._result = result

    async def execute(self, data: object) -> InitialContentSyncRequestResult:
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_request_initial_content_sync] = (
        lambda: FakeInitialContentSyncRequest(
            InitialContentSyncRequestResult(
                outbox_event_id=OUTBOX_EVENT_ID,
                social_account_id=SOCIAL_ACCOUNT_ID,
            )
        )
    )
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_initial_sync_api_queues_safe_operation(client: TestClient) -> None:
    response = cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/social-accounts/{SOCIAL_ACCOUNT_ID}/content/initial-sync-async",
            headers={"X-Development-Creator-Id": str(CREATOR_ID)},
            params={"page_size": 25, "max_pages": 3},
        ),
    )

    assert response.status_code == 202
    assert response.json() == {
        "outbox_event_id": str(OUTBOX_EVENT_ID),
        "social_account_id": str(SOCIAL_ACCOUNT_ID),
        "status": "queued",
    }
    assert "token" not in response.text.lower()
    assert "secret" not in response.text.lower()


@pytest.mark.parametrize(
    ("error", "expected_status", "detail"),
    (
        (
            InitialContentSyncRequestError("social_account_not_owned"),
            404,
            "Social account not found",
        ),
        (InitialContentSyncRequestError("invalid_max_pages"), 422, "Invalid initial sync bounds"),
    ),
)
def test_initial_sync_api_maps_safe_errors(
    error: Exception, expected_status: int, detail: str
) -> None:
    app.dependency_overrides[get_request_initial_content_sync] = _service_override(error)
    with TestClient(app) as client:
        response = cast(
            Response,
            client.post(  # pyright: ignore[reportUnknownMemberType]
                f"/api/v1/social-accounts/{SOCIAL_ACCOUNT_ID}/content/initial-sync-async",
                headers={"X-Development-Creator-Id": str(CREATOR_ID)},
            ),
        )
    assert response.status_code == expected_status
    assert response.json() == {"detail": detail}
    app.dependency_overrides.clear()


def test_initial_sync_api_enforces_max_pages_bound(client: TestClient) -> None:
    response = cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/social-accounts/{SOCIAL_ACCOUNT_ID}/content/initial-sync-async",
            headers={"X-Development-Creator-Id": str(CREATOR_ID)},
            params={"max_pages": 101},
        ),
    )
    assert response.status_code == 422


def test_initial_sync_route_does_not_import_temporal() -> None:
    source = (
        Path(__file__).parents[1] / "src/app/api/routes/social_account_content.py"
    ).read_text()
    imported_modules = [
        node.module or ""
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom)
    ]
    assert all(not module.startswith("temporal") for module in imported_modules)


def _service_override(
    result: InitialContentSyncRequestResult | Exception,
) -> Callable[[], FakeInitialContentSyncRequest]:
    def override() -> FakeInitialContentSyncRequest:
        return FakeInitialContentSyncRequest(result)

    return override
