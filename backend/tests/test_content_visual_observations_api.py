from collections.abc import Generator
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import (
    get_list_content_visual_observations,
    get_register_content_visual_observation,
)
from app.content.visual_observations import (
    ContentVisualObservation,
    ContentVisualObservationNotFoundError,
    RegisterContentVisualObservationInput,
)
from app.main import app

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
ASSET_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
OTHER_CONTENT_ID = UUID("11111111-1111-1111-1111-111111111111")
OTHER_ASSET_ID = UUID("22222222-2222-2222-2222-222222222222")
EMPTY_ASSET_ID = UUID("33333333-3333-3333-3333-333333333333")


def item() -> ContentVisualObservation:
    return ContentVisualObservation(
        UUID(int=1),
        ASSET_ID,
        0,
        "scene",
        "Creator-authored fact",
        "a" * 64,
        datetime(2026, 9, 11, tzinfo=UTC),
    )


class RegisterService:
    def __init__(self) -> None:
        self.inputs: list[RegisterContentVisualObservationInput] = []

    async def execute(
        self, data: RegisterContentVisualObservationInput
    ) -> ContentVisualObservation:
        self.inputs.append(data)
        if data.creator_id != CREATOR_ID or (data.content_item_id, data.media_asset_id) != (
            CONTENT_ID,
            ASSET_ID,
        ):
            raise ContentVisualObservationNotFoundError
        return item()


class ListService:
    async def execute(
        self, creator_id: UUID, content_item_id: UUID, media_asset_id: UUID, limit: int = 25
    ) -> tuple[ContentVisualObservation, ...]:
        if creator_id != CREATOR_ID or (content_item_id, media_asset_id) not in {
            (CONTENT_ID, ASSET_ID),
            (CONTENT_ID, EMPTY_ASSET_ID),
            (OTHER_CONTENT_ID, OTHER_ASSET_ID),
        }:
            raise ContentVisualObservationNotFoundError
        if media_asset_id == EMPTY_ASSET_ID:
            return ()
        return (
            ContentVisualObservation(
                UUID(int=2), ASSET_ID, 0, "scene", "first", "b" * 64, item().created_at
            ),
            item(),
        )


@pytest.fixture
def client() -> Generator[TestClient]:
    register = RegisterService()
    app.dependency_overrides[get_register_content_visual_observation] = lambda: register
    app.dependency_overrides[get_list_content_visual_observations] = lambda: ListService()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_visual_observation_api_lifecycle_safety_and_validation(client: TestClient) -> None:
    path = f"/api/v1/content/{CONTENT_ID}/media-assets/{ASSET_ID}/visual-observations"
    headers = {"X-Development-Creator-Id": str(CREATOR_ID)}
    payload = {
        "observed_at_ms": 0,
        "observation_kind": "scene",
        "observation": "Creator-authored fact",
        "sha256": "a" * 64,
    }
    created = cast(
        Response,
        client.post(path, json=payload, headers=headers),  # pyright: ignore[reportUnknownMemberType]
    )
    repeated = cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            path,
            json={**payload, "observation": "Later transport text"},
            headers=headers,
        ),
    )
    listed = cast(Response, client.get(path, headers=headers))  # pyright: ignore[reportUnknownMemberType]
    assert created.status_code == 201 and created.json() == {
        "id": str(UUID(int=1)),
        "media_asset_id": str(ASSET_ID),
        "observed_at_ms": 0,
        "observation_kind": "scene",
        "observation": "Creator-authored fact",
        "sha256": "a" * 64,
        "created_at": "2026-09-11T00:00:00Z",
    }
    assert repeated.status_code == 201 and repeated.json() == created.json()
    assert listed.status_code == 200
    assert [entry["id"] for entry in listed.json()] == [str(UUID(int=2)), str(UUID(int=1))]
    register = cast(
        RegisterService,
        app.dependency_overrides[get_register_content_visual_observation](),
    )
    assert register.inputs == [
        RegisterContentVisualObservationInput(
            CREATOR_ID,
            CONTENT_ID,
            ASSET_ID,
            0,
            "scene",
            "Creator-authored fact",
            "a" * 64,
        ),
        RegisterContentVisualObservationInput(
            CREATOR_ID,
            CONTENT_ID,
            ASSET_ID,
            0,
            "scene",
            "Later transport text",
            "a" * 64,
        ),
    ]
    invalid = cast(
        Response,
        client.post(  # pyright: ignore[reportUnknownMemberType]
            path,
            json={**payload, "sha256": "bad"},
            headers=headers,
        ),
    )
    invalid_payloads = (
        {**payload, "observed_at_ms": -1},
        {**payload, "observation_kind": " "},
        {**payload, "observation_kind": "x" * 65},
        {**payload, "observation": " "},
        {**payload, "observation": "x" * 1001},
    )
    invalid_responses = [
        cast(
            Response,
            client.post(  # pyright: ignore[reportUnknownMemberType]
                path,
                json=value,
                headers=headers,
            ),
        )
        for value in invalid_payloads
    ]
    foreign = cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            path,
            headers={"X-Development-Creator-Id": str(UUID(int=7))},
        ),
    )
    assert invalid.status_code == 422
    assert all(response.status_code == 422 for response in invalid_responses)
    assert foreign.status_code == 404
    assert cast(Response, client.get(path + "?limit=0", headers=headers)).status_code == 422  # pyright: ignore[reportUnknownMemberType]
    assert cast(Response, client.get(path + "?limit=101", headers=headers)).status_code == 422  # pyright: ignore[reportUnknownMemberType]
    empty = cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/content/{CONTENT_ID}/media-assets/{EMPTY_ASSET_ID}/visual-observations",
            headers=headers,
        ),
    )
    mismatch = cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/content/{OTHER_CONTENT_ID}/media-assets/{ASSET_ID}/visual-observations",
            headers=headers,
        ),
    )
    assert empty.status_code == 200 and empty.json() == []
    assert mismatch.status_code == 404
    missing = cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/content/{UUID(int=9)}/media-assets/{ASSET_ID}/visual-observations",
            headers=headers,
        ),
    )
    assert missing.status_code == 404
    for unsafe in ("provider", "payload", "token", "storage", "credential", "vault", "orm"):
        assert unsafe not in created.text
