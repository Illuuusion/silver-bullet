from collections.abc import Generator
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import (
    get_create_content_brief_outcome_learning,
    get_list_content_brief_outcome_learnings,
)
from app.main import app
from app.planning.content_brief_outcome_learnings import (
    ContentBriefOutcomeLearning,
    ContentBriefOutcomeLearningNotFoundError,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
FOREIGN_CREATOR_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
BRIEF_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
SNAPSHOT_ID = UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727")
NOW = datetime(2026, 9, 9, tzinfo=UTC)


class FakeCreate:
    async def execute(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
        data: object,
    ) -> ContentBriefOutcomeLearning:
        if creator_id != CREATOR_ID or content_brief_id != BRIEF_ID:
            raise ContentBriefOutcomeLearningNotFoundError
        return learning()


class FakeList:
    async def execute(
        self, creator_id: UUID, content_brief_id: UUID, limit: int = 25
    ) -> tuple[ContentBriefOutcomeLearning, ...]:
        if creator_id != CREATOR_ID or content_brief_id != BRIEF_ID:
            raise ContentBriefOutcomeLearningNotFoundError
        return (learning(),)


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_create_content_brief_outcome_learning] = lambda: FakeCreate()
    app.dependency_overrides[get_list_content_brief_outcome_learnings] = lambda: FakeList()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_outcome_learning_api_creates_and_lists_safe_owned_artifacts(client: TestClient) -> None:
    created = request(client, "post")
    listed = request(client, "get")

    assert created.status_code == 201
    assert created.json()["content_brief_id"] == str(BRIEF_ID)
    assert created.json()["outcome_snapshot_id"] == str(SNAPSHOT_ID)
    assert listed.status_code == 200
    assert listed.json()[0]["id"] == created.json()["id"]
    for unsafe in ("token", "secret", "payload", "provider", "vault", "orm", "evidence"):
        assert unsafe not in created.text
        assert unsafe not in listed.text


def test_outcome_learning_api_maps_ownership_and_input_errors_safely(client: TestClient) -> None:
    assert request(client, "post", creator_id=FOREIGN_CREATOR_ID).status_code == 404
    assert request(client, "get", creator_id=FOREIGN_CREATOR_ID).status_code == 404
    assert request(client, "post", request_body={**body(), "what_worked": ""}).status_code == 422
    assert request(client, "get", limit=0).status_code == 422


def request(
    client: TestClient,
    method: str,
    creator_id: UUID = CREATOR_ID,
    request_body: dict[str, str] | None = None,
    limit: int | None = None,
) -> Response:
    path = f"/api/v1/creator/content-briefs/{BRIEF_ID}/outcome-learnings"
    if limit is not None:
        path = f"{path}?limit={limit}"
    headers = {"X-Development-Creator-Id": str(creator_id)}
    if method == "post":
        return cast(
            Response,
            client.post(  # pyright: ignore[reportUnknownMemberType]
                path,
                headers=headers,
                json=body() if request_body is None else request_body,
            ),
        )
    return cast(Response, client.get(path, headers=headers))  # pyright: ignore[reportUnknownMemberType]


def body() -> dict[str, str]:
    return {
        "outcome_snapshot_id": str(SNAPSHOT_ID),
        "what_worked": "A concise hook held attention.",
        "what_to_change": "Open with the outcome sooner.",
    }


def learning() -> ContentBriefOutcomeLearning:
    return ContentBriefOutcomeLearning(
        id=UUID("d1172f8e-2cbf-47a2-a327-03c1b1114ff7"),
        creator_id=CREATOR_ID,
        content_brief_id=BRIEF_ID,
        outcome_snapshot_id=SNAPSHOT_ID,
        what_worked="A concise hook held attention.",
        what_to_change="Open with the outcome sooner.",
        created_at=NOW,
    )
