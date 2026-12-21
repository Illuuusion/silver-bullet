from collections.abc import Generator
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.api.dependencies import get_list_content_media_assets, get_register_content_media_asset
from app.content.media_assets import (
    ContentMediaAsset,
    ContentMediaAssetNotFoundError,
    RegisterContentMediaAssetInput,
)
from app.main import app

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")


class Service:
    async def execute(
        self, creator_id: UUID, content_item_id: UUID
    ) -> tuple[ContentMediaAsset, ...]:
        if creator_id != CREATOR_ID or content_item_id != CONTENT_ID:
            raise ContentMediaAssetNotFoundError
        return (asset(),)


class RegisterService:
    def __init__(self) -> None:
        self.inputs: list[RegisterContentMediaAssetInput] = []

    async def execute(self, data: RegisterContentMediaAssetInput) -> ContentMediaAsset:
        self.inputs.append(data)
        if data.creator_id != CREATOR_ID or data.content_item_id != CONTENT_ID:
            raise ContentMediaAssetNotFoundError
        return asset()


@pytest.fixture
def client() -> Generator[TestClient]:
    app.dependency_overrides[get_list_content_media_assets] = lambda: Service()
    register = RegisterService()
    app.dependency_overrides[get_register_content_media_asset] = lambda: register
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_media_asset_list_is_creator_scoped_and_safe(client: TestClient) -> None:
    response = cast(
        Response,
        client.get(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/content/{CONTENT_ID}/media-assets",
            headers={"X-Development-Creator-Id": str(CREATOR_ID)},
        ),
    )
    assert response.status_code == 200 and response.json()[0]["storage_key"] == "opaque/key"
    assert (
        cast(
            Response,
            client.get(  # pyright: ignore[reportUnknownMemberType]
                f"/api/v1/content/{CONTENT_ID}/media-assets",
                headers={"X-Development-Creator-Id": str(UUID(int=2))},
            ),
        ).status_code
        == 404
    )
    for unsafe in ("url", "payload", "provider", "token", "credential"):
        assert unsafe not in response.text


def test_media_asset_registration_is_safe_idempotent_and_validated(client: TestClient) -> None:
    payload = {
        "storage_key": "opaque/key",
        "media_kind": "video",
        "content_type": "video/mp4",
        "byte_size": 12,
        "sha256": "a" * 64,
    }
    headers = {"X-Development-Creator-Id": str(CREATOR_ID)}
    first = cast(Response, client.post(  # pyright: ignore[reportUnknownMemberType]
        f"/api/v1/content/{CONTENT_ID}/media-assets", json=payload, headers=headers
    ))
    second = cast(Response, client.post(  # pyright: ignore[reportUnknownMemberType]
        f"/api/v1/content/{CONTENT_ID}/media-assets",
        json={**payload, "storage_key": "changed"},
        headers=headers,
    ))
    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()
    register = app.dependency_overrides[get_register_content_media_asset]()
    assert register.inputs[0] == RegisterContentMediaAssetInput(
        CREATOR_ID, CONTENT_ID, "opaque/key", "video", "video/mp4", 12, "a" * 64
    )
    assert register.inputs[1].storage_key == "changed"
    assert (
        cast(Response, client.post(  # pyright: ignore[reportUnknownMemberType]
            f"/api/v1/content/{UUID(int=3)}/media-assets", json=payload, headers=headers
        )).status_code
        == 404
    )  # pyright: ignore[reportUnknownMemberType]
    for invalid in (
        {**payload, "storage_key": ""},
        {**payload, "storage_key": "x" * 1025},
        {**payload, "media_kind": "audio"},
        {**payload, "content_type": ""},
        {**payload, "byte_size": 0},
        {**payload, "sha256": "bad"},
    ):
        assert (
            cast(Response, client.post(  # pyright: ignore[reportUnknownMemberType]
                f"/api/v1/content/{CONTENT_ID}/media-assets", json=invalid, headers=headers
            )).status_code
            == 422
        )  # pyright: ignore[reportUnknownMemberType]
    for unsafe in ("url", "payload", "token", "credential", "vault", "orm"):
        assert unsafe not in first.text


def asset() -> ContentMediaAsset:
    return ContentMediaAsset(
        UUID(int=1),
        CONTENT_ID,
        "opaque/key",
        "video",
        "video/mp4",
        12,
        "a" * 64,
        datetime(2026, 9, 10, tzinfo=UTC),
    )
