from __future__ import annotations

from collections.abc import Callable, Generator
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import get_list_and_persist_social_account_content_page
from app.main import app
from app.social.application.content_listing_dtos import ContentPagePersistenceResult
from app.social.application.dtos import ContentItemRecord
from app.social.application.errors import ContentSyncError, OAuthProviderError

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
SOCIAL_ACCOUNT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")
CONTENT_ITEM_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")


class FakeContentPageSync:
    def __init__(self, result: ContentPagePersistenceResult | Exception) -> None:
        self._result = result
        self.calls = 0

    async def execute(self, data: object) -> ContentPagePersistenceResult:
        self.calls += 1
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_list_and_persist_social_account_content_page] = lambda: (
        FakeContentPageSync(success_result())
    )
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_content_page_sync_returns_safe_canonical_result(client: TestClient) -> None:
    response = cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/social-accounts/{SOCIAL_ACCOUNT_ID}/content/sync-page",
            headers={"X-Development-Creator-Id": str(CREATOR_ID)},
            params={"cursor": "after-1", "page_size": 25},
        ),
    )

    assert response.status_code == 200
    assert response.json() == {
        "content_item_ids": [str(CONTENT_ITEM_ID)],
        "next_cursor": "after-2",
        "created_count": 1,
        "updated_count": 0,
    }
    assert "access_token" not in response.text
    assert "raw_payload" not in response.text


def test_content_page_sync_sanitizes_provider_and_ownership_failures() -> None:
    cases: tuple[tuple[Exception, int, str], ...] = (
        (
            OAuthProviderError("authentication_or_permission_failure"),
            403,
            "Instagram media listing failed",
        ),
        (ContentSyncError("social_account_not_owned"), 404, "Social account not found"),
    )
    for error, expected_status, expected_detail in cases:
        app.dependency_overrides[get_list_and_persist_social_account_content_page] = (
            _service_override(error)
        )
        with TestClient(app) as client:
            response = cast(
                Response,
                client.post(  # pyright: ignore[reportUnknownMemberType]
                    f"/api/v1/social-accounts/{SOCIAL_ACCOUNT_ID}/content/sync-page",
                    headers={"X-Development-Creator-Id": str(CREATOR_ID)},
                ),
            )
        assert response.status_code == expected_status
        assert response.json() == {"detail": expected_detail}
        assert "access-token-secret" not in response.text
    app.dependency_overrides.clear()


def success_result() -> ContentPagePersistenceResult:
    return ContentPagePersistenceResult(
        content_items=(
            ContentItemRecord(
                id=CONTENT_ITEM_ID,
                social_account_id=SOCIAL_ACCOUNT_ID,
                provider_content_id="reel-1",
            ),
        ),
        next_cursor="after-2",
        created_count=1,
        updated_count=0,
    )


def _service_override(
    result: ContentPagePersistenceResult | Exception,
) -> Callable[[], FakeContentPageSync]:
    def override() -> FakeContentPageSync:
        return FakeContentPageSync(result)

    return override
