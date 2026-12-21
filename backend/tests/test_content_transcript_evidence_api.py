from collections.abc import Generator
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import (
    get_content_transcript_evidence,
    get_list_content_transcript_evidence,
)
from app.content.transcripts import ContentTranscriptEvidence, ContentTranscriptNotFoundError
from app.main import app

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_A, CONTENT_B = UUID(int=1), UUID(int=2)
ASSET_A, ASSET_B = UUID(int=3), UUID(int=4)
TRANSCRIPT_A, TRANSCRIPT_B = UUID(int=5), UUID(int=6)


class Service:
    async def execute(
        self, creator_id: UUID, content_id: UUID, asset_id: UUID, transcript_id: UUID
    ) -> ContentTranscriptEvidence:
        if creator_id != CREATOR_ID or (content_id, asset_id, transcript_id) not in {
            (CONTENT_A, ASSET_A, TRANSCRIPT_A),
            (CONTENT_B, ASSET_B, TRANSCRIPT_B),
        }:
            raise ContentTranscriptNotFoundError
        return ContentTranscriptEvidence(transcript_id, asset_id, "en", "a" * 64, 10, 6, 2, 3)


class Feed:
    async def execute(
        self, creator_id: UUID, content_id: UUID, limit: int = 25
    ) -> tuple[ContentTranscriptEvidence, ...]:
        if creator_id != CREATOR_ID or content_id not in {CONTENT_A, CONTENT_B}:
            raise ContentTranscriptNotFoundError
        if content_id == CONTENT_B:
            return ()
        return (
            ContentTranscriptEvidence(TRANSCRIPT_B, ASSET_B, "en", "b" * 64, 3, 3, 1, 1),
            ContentTranscriptEvidence(TRANSCRIPT_A, ASSET_A, "en", "a" * 64, 10, 6, 2, 3),
        )[:limit]


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_content_transcript_evidence] = lambda: Service()
    app.dependency_overrides[get_list_content_transcript_evidence] = lambda: Feed()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_evidence_api_is_safe_and_scoped(client: TestClient) -> None:
    path = f"/api/v1/content/{CONTENT_A}/media-assets/{ASSET_A}/transcripts/{TRANSCRIPT_A}/evidence"
    headers = {"X-Development-Creator-Id": str(CREATOR_ID)}
    response = cast(Response, client.get(path, headers=headers))  # pyright: ignore[reportUnknownMemberType]
    assert response.status_code == 200
    assert response.json() == {
        "transcript_id": str(TRANSCRIPT_A),
        "media_asset_id": str(ASSET_A),
        "language": "en",
        "sha256": "a" * 64,
        "character_count": 10,
        "non_whitespace_character_count": 6,
        "line_count": 2,
        "whitespace_delimited_token_count": 3,
    }
    assert (
        cast(
            Response,
            client.get(path, headers={"X-Development-Creator-Id": str(UUID(int=7))}),  # pyright: ignore[reportUnknownMemberType]
        ).status_code
        == 404
    )  # pyright: ignore[reportUnknownMemberType]
    assert (
        cast(
            Response,
            client.get(path.replace(str(TRANSCRIPT_A), str(UUID(int=8))), headers=headers),  # pyright: ignore[reportUnknownMemberType]
        ).status_code
        == 404
    )  # pyright: ignore[reportUnknownMemberType]
    mismatch = (
        f"/api/v1/content/{CONTENT_B}/media-assets/{ASSET_A}/transcripts/{TRANSCRIPT_A}/evidence"
    )
    assert cast(Response, client.get(mismatch, headers=headers)).status_code == 404  # pyright: ignore[reportUnknownMemberType]
    for unsafe in (
        "text",
        "provider",
        "payload",
        "storage_key",
        "credential",
        "vault",
        "orm",
    ):
        assert unsafe not in response.text


def test_content_evidence_feed_is_safe_bounded_and_scoped(client: TestClient) -> None:
    headers = {"X-Development-Creator-Id": str(CREATOR_ID)}
    path = f"/api/v1/content/{CONTENT_A}/transcript-evidence"
    response = cast(Response, client.get(path, headers=headers))  # pyright: ignore[reportUnknownMemberType]
    assert response.status_code == 200
    assert response.json() == [
        {
            "transcript_id": str(TRANSCRIPT_B),
            "media_asset_id": str(ASSET_B),
            "language": "en",
            "sha256": "b" * 64,
            "character_count": 3,
            "non_whitespace_character_count": 3,
            "line_count": 1,
            "whitespace_delimited_token_count": 1,
        },
        {
            "transcript_id": str(TRANSCRIPT_A),
            "media_asset_id": str(ASSET_A),
            "language": "en",
            "sha256": "a" * 64,
            "character_count": 10,
            "non_whitespace_character_count": 6,
            "line_count": 2,
            "whitespace_delimited_token_count": 3,
        },
    ]
    empty = cast(
        Response, client.get(f"/api/v1/content/{CONTENT_B}/transcript-evidence", headers=headers)  # pyright: ignore[reportUnknownMemberType]
    )  # pyright: ignore[reportUnknownMemberType]
    assert empty.status_code == 200 and empty.json() == []
    assert (
        cast(
            Response, client.get(path, headers={"X-Development-Creator-Id": str(UUID(int=9))})  # pyright: ignore[reportUnknownMemberType]
        ).status_code
        == 404
    )  # pyright: ignore[reportUnknownMemberType]
    assert (
        cast(
            Response,
            client.get(f"/api/v1/content/{UUID(int=10)}/transcript-evidence", headers=headers),  # pyright: ignore[reportUnknownMemberType]
        ).status_code
        == 404
    )  # pyright: ignore[reportUnknownMemberType]
    assert cast(Response, client.get(path + "?limit=0", headers=headers)).status_code == 422  # pyright: ignore[reportUnknownMemberType]
    assert cast(Response, client.get(path + "?limit=101", headers=headers)).status_code == 422  # pyright: ignore[reportUnknownMemberType]
    for unsafe in ("text", "provider", "payload", "storage_key", "credential", "vault", "orm"):
        assert unsafe not in response.text
