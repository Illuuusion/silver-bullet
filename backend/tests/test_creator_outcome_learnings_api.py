from collections.abc import Generator
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import get_list_creator_outcome_learnings
from app.main import app
from app.planning.content_brief_outcome_learnings import ContentBriefOutcomeLearning

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
FOREIGN_CREATOR_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
EMPTY_CREATOR_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
NOW = datetime(2026, 9, 9, tzinfo=UTC)


class FakeFeed:
    async def execute(
        self,
        creator_id: UUID,
        limit: int = 25,
    ) -> tuple[ContentBriefOutcomeLearning, ...]:
        if creator_id != CREATOR_ID:
            return ()
        return (newer_learning(), older_learning())[:limit]


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_list_creator_outcome_learnings] = lambda: FakeFeed()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_creator_outcome_learning_feed_is_ordered_scoped_and_safe(client: TestClient) -> None:
    response = request(client)
    foreign = request(client, creator_id=FOREIGN_CREATOR_ID)
    empty = request(client, creator_id=EMPTY_CREATOR_ID)

    assert response.status_code == 200
    assert [item["id"] for item in response.json()] == [
        str(newer_learning().id),
        str(older_learning().id),
    ]
    assert foreign.status_code == 200
    assert foreign.json() == []
    assert empty.status_code == 200
    assert empty.json() == []
    for unsafe in ("token", "secret", "payload", "provider", "vault", "evidence", "snapshot_json"):
        assert unsafe not in response.text


def test_creator_outcome_learning_feed_handles_bounds_and_empty_result(client: TestClient) -> None:
    assert request(client, limit=1).json() == [response(newer_learning())]
    assert request(client, limit=0).status_code == 422
    assert request(client, limit=101).status_code == 422


def request(
    client: TestClient,
    creator_id: UUID = CREATOR_ID,
    limit: int | None = None,
) -> Response:
    path = "/api/v1/creator/outcome-learnings"
    if limit is not None:
        path = f"{path}?limit={limit}"
    return cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            path,
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )


def response(learning: ContentBriefOutcomeLearning) -> dict[str, str]:
    return {
        "id": str(learning.id),
        "content_brief_id": str(learning.content_brief_id),
        "outcome_snapshot_id": str(learning.outcome_snapshot_id),
        "what_worked": learning.what_worked,
        "what_to_change": learning.what_to_change,
        "created_at": learning.created_at.isoformat().replace("+00:00", "Z"),
    }


def newer_learning() -> ContentBriefOutcomeLearning:
    return learning(UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"), "Newer")


def older_learning() -> ContentBriefOutcomeLearning:
    return learning(UUID("11111111-1111-1111-1111-111111111111"), "Older")


def learning(learning_id: UUID, what_worked: str) -> ContentBriefOutcomeLearning:
    return ContentBriefOutcomeLearning(
        id=learning_id,
        creator_id=CREATOR_ID,
        content_brief_id=UUID("eaafba1a-65da-4431-84c0-82b3b4551d30"),
        outcome_snapshot_id=UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727"),
        what_worked=what_worked,
        what_to_change="Change",
        created_at=NOW,
    )
