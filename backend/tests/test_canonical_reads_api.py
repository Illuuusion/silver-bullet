from collections.abc import Generator
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import get_canonical_read_service
from app.main import app
from app.social.application.read_dtos import ReadContentItem, ReadMetricSnapshot, ReadSocialAccount

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
ACCOUNT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")
CONTENT_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
NOW = datetime(2026, 9, 7, tzinfo=UTC)


class FakeCanonicalReadService:
    async def list_social_accounts(self, creator_id: UUID) -> tuple[ReadSocialAccount, ...]:
        return accounts() if creator_id == CREATOR_ID else ()

    async def list_content(
        self, creator_id: UUID, account_id: UUID, limit: int, offset: int
    ) -> tuple[ReadContentItem, ...]:
        if creator_id != CREATOR_ID or account_id != ACCOUNT_ID:
            return ()
        return content()[offset : offset + limit]

    async def list_metrics(
        self, creator_id: UUID, content_id: UUID, metric_name: str | None
    ) -> tuple[ReadMetricSnapshot, ...]:
        if creator_id != CREATOR_ID or content_id != CONTENT_ID:
            return ()
        return tuple(
            item for item in metrics() if metric_name is None or item.metric_name == metric_name
        )


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_canonical_read_service] = lambda: FakeCanonicalReadService()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_list_accounts_returns_safe_creator_owned_records(client: TestClient) -> None:
    response = request(client, "/api/v1/social-accounts")
    assert response.status_code == 200
    assert response.json() == [
        {
            "id": str(ACCOUNT_ID),
            "provider": "instagram",
            "provider_account_id": "17841400000000000",
            "username": "creator",
            "display_name": "Creator",
            "account_type": "CREATOR",
            "created_at": api_datetime(NOW),
            "updated_at": api_datetime(NOW),
        }
    ]
    assert "secret" not in response.text and "token" not in response.text


def test_list_accounts_is_empty_for_another_creator(client: TestClient) -> None:
    response = request(
        client, "/api/v1/social-accounts", creator_id=UUID("be63f830-cb39-4513-a1a1-04894b32888c")
    )
    assert response.status_code == 200 and response.json() == []


def test_list_content_paginates_and_does_not_leak_payloads(client: TestClient) -> None:
    response = request(client, f"/api/v1/social-accounts/{ACCOUNT_ID}/content?limit=1&offset=1")
    assert response.status_code == 200
    assert response.json()[0]["provider_content_id"] == "reel-2"
    assert "raw_payload" not in response.text and "secret" not in response.text


def test_list_content_enforces_limit_and_owner_boundary(client: TestClient) -> None:
    invalid_limit = request(client, f"/api/v1/social-accounts/{ACCOUNT_ID}/content?limit=101")
    other_creator = request(
        client,
        f"/api/v1/social-accounts/{ACCOUNT_ID}/content",
        creator_id=UUID("be63f830-cb39-4513-a1a1-04894b32888c"),
    )
    assert invalid_limit.status_code == 422
    assert other_creator.status_code == 200 and other_creator.json() == []


def test_list_metrics_filters_history_in_deterministic_order(client: TestClient) -> None:
    response = request(client, f"/api/v1/content/{CONTENT_ID}/metrics?metric_name=views")
    assert response.status_code == 200
    assert response.json() == [
        {"metric_name": "views", "metric_value": "120", "observed_at": api_datetime(NOW)}
    ]
    assert "payload" not in response.text and "token" not in response.text


def test_list_metrics_enforces_owner_boundary_and_returns_empty_history(client: TestClient) -> None:
    other_creator = request(
        client,
        f"/api/v1/content/{CONTENT_ID}/metrics",
        creator_id=UUID("be63f830-cb39-4513-a1a1-04894b32888c"),
    )
    empty = request(
        client, f"/api/v1/content/{UUID('be63f830-cb39-4513-a1a1-04894b32888c')}/metrics"
    )
    assert other_creator.status_code == 200 and other_creator.json() == []
    assert empty.status_code == 200 and empty.json() == []


def request(client: TestClient, path: str, creator_id: UUID = CREATOR_ID) -> Response:
    return cast(Response, client.get(path, headers={"X-Development-Creator-Id": str(creator_id)}))  # pyright: ignore[reportUnknownMemberType]


def accounts() -> tuple[ReadSocialAccount, ...]:
    return (
        ReadSocialAccount(
            id=ACCOUNT_ID,
            provider="instagram",
            provider_account_id="17841400000000000",
            handle="creator",
            display_name="Creator",
            account_type="CREATOR",
            created_at=NOW,
            updated_at=NOW,
        ),
    )


def content() -> tuple[ReadContentItem, ...]:
    return (
        ReadContentItem(
            id=CONTENT_ID,
            provider_content_id="reel-1",
            kind="short_video",
            caption="First",
            permalink="https://example.test/1",
            published_at=NOW,
            duration_seconds=Decimal("12.5"),
            created_at=NOW,
            updated_at=NOW,
        ),
        ReadContentItem(
            id=UUID("be63f830-cb39-4513-a1a1-04894b32888c"),
            provider_content_id="reel-2",
            kind="short_video",
            caption=None,
            permalink=None,
            published_at=None,
            duration_seconds=None,
            created_at=NOW,
            updated_at=NOW,
        ),
    )


def metrics() -> tuple[ReadMetricSnapshot, ...]:
    return (
        ReadMetricSnapshot(metric_name="views", metric_value=Decimal("120"), observed_at=NOW),
        ReadMetricSnapshot(metric_name="reach", metric_value=Decimal("100"), observed_at=NOW),
    )


def api_datetime(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")
