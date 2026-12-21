from collections.abc import Generator
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import get_list_content_transcripts, get_register_content_transcript
from app.content.transcripts import (
    ContentTranscript,
    ContentTranscriptNotFoundError,
    RegisterContentTranscriptInput,
)
from app.main import app

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
OTHER_CONTENT_ID = UUID("22222222-2222-2222-2222-222222222222")
ASSET_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
EMPTY_ASSET_ID = UUID("11111111-1111-1111-1111-111111111111")
OTHER_ASSET_ID = UUID("33333333-3333-3333-3333-333333333333")


class Register:
    def __init__(self) -> None:
        self.inputs: list[RegisterContentTranscriptInput] = []

    async def execute(self, data: RegisterContentTranscriptInput) -> ContentTranscript:
        self.inputs.append(data)
        if data.creator_id != CREATOR_ID or (data.content_item_id, data.media_asset_id) not in {
            (CONTENT_ID, ASSET_ID),
            (OTHER_CONTENT_ID, OTHER_ASSET_ID),
        }:
            raise ContentTranscriptNotFoundError
        return transcript()


class List:
    async def execute(
        self, creator_id: UUID, content_id: UUID, asset_id: UUID, limit: int = 25
    ) -> tuple[ContentTranscript, ...]:
        if creator_id != CREATOR_ID or (content_id, asset_id) not in {
            (CONTENT_ID, ASSET_ID),
            (CONTENT_ID, EMPTY_ASSET_ID),
            (OTHER_CONTENT_ID, OTHER_ASSET_ID),
        }:
            raise ContentTranscriptNotFoundError
        if asset_id == EMPTY_ASSET_ID:
            return ()
        return (transcript(),)


@pytest.fixture
def client() -> Generator[TestClient]:
    register = Register()
    app.dependency_overrides[get_register_content_transcript] = lambda: register
    app.dependency_overrides[get_list_content_transcripts] = lambda: List()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_transcript_api_lifecycle_safety_and_validation(client: TestClient) -> None:
    path = f"/api/v1/content/{CONTENT_ID}/media-assets/{ASSET_ID}/transcripts"
    headers = {"X-Development-Creator-Id": str(CREATOR_ID)}
    payload = {"language": "en", "text": "hello", "sha256": "a" * 64}
    first = cast(Response, client.post(path, json=payload, headers=headers))  # pyright: ignore[reportUnknownMemberType]
    second = cast(Response, client.post(path, json=payload, headers=headers))  # pyright: ignore[reportUnknownMemberType]
    assert first.status_code == second.status_code == 201 and first.json() == second.json()
    assert cast(Register, app.dependency_overrides[get_register_content_transcript]()).inputs[
        0
    ] == RegisterContentTranscriptInput(CREATOR_ID, CONTENT_ID, ASSET_ID, "en", "hello", "a" * 64)
    assert cast(Response, client.get(path, headers=headers)).status_code == 200  # pyright: ignore[reportUnknownMemberType]
    empty = cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/content/{CONTENT_ID}/media-assets/{EMPTY_ASSET_ID}/transcripts",
            headers=headers,
        ),
    )  # pyright: ignore[reportUnknownMemberType]
    assert empty.status_code == 200 and empty.json() == []
    assert (
        cast(
            Response, client.post(path, json={**payload, "sha256": "bad"}, headers=headers)  # pyright: ignore[reportUnknownMemberType]
        ).status_code
        == 422
    )  # pyright: ignore[reportUnknownMemberType]
    assert (
        cast(
            Response, client.get(path, headers={"X-Development-Creator-Id": str(UUID(int=7))})  # pyright: ignore[reportUnknownMemberType]
        ).status_code
        == 404
    )  # pyright: ignore[reportUnknownMemberType]
    assert (
        cast(
            Response,
            client.get(  # pyright: ignore[reportUnknownMemberType]
                f"/api/v1/content/{OTHER_CONTENT_ID}/media-assets/{ASSET_ID}/transcripts",
                headers=headers,
            ),
        ).status_code
        == 404
    )  # pyright: ignore[reportUnknownMemberType]
    assert cast(Response, client.get(path + "?limit=0", headers=headers)).status_code == 422  # pyright: ignore[reportUnknownMemberType]
    assert (
        cast(
            Response,
            client.get(  # pyright: ignore[reportUnknownMemberType]
                f"/api/v1/content/{UUID(int=9)}/media-assets/{ASSET_ID}/transcripts",
                headers=headers,
            ),
        ).status_code
        == 404
    )  # pyright: ignore[reportUnknownMemberType]
    for unsafe in ("provider", "payload", "token", "credential", "vault", "url", "orm"):
        assert unsafe not in first.text


def transcript() -> ContentTranscript:
    return ContentTranscript(
        UUID(int=1), ASSET_ID, "en", "hello", "a" * 64, datetime(2026, 9, 10, tzinfo=UTC)
    )
