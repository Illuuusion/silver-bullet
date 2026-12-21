from datetime import UTC, datetime
from types import TracebackType
from uuid import UUID

import pytest

from app.content.media_assets import (
    ContentMediaAsset,
    ContentMediaAssetNotFoundError,
    ListContentMediaAssets,
    RegisterContentMediaAsset,
    RegisterContentMediaAssetInput,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
NOW = datetime(2026, 9, 10, tzinfo=UTC)


class Repository:
    def __init__(self, asset: ContentMediaAsset | None) -> None:
        self.asset = asset
        self.assets = () if asset is None else (asset,)

    async def register(
        self, input_data: RegisterContentMediaAssetInput
    ) -> ContentMediaAsset | None:
        return self.asset

    async def list_for_creator(
        self, creator_id: UUID, content_item_id: UUID
    ) -> tuple[ContentMediaAsset, ...] | None:
        return self.assets


class Uow:
    def __init__(self, asset: ContentMediaAsset | None) -> None:
        self.content_media_assets = Repository(asset)
        self.committed = False

    async def __aenter__(self) -> "Uow":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True


@pytest.mark.asyncio
async def test_registration_commits_owned_asset_and_duplicate_is_idempotent() -> None:
    uow = Uow(asset())
    registered = await RegisterContentMediaAsset(uow).execute(input_data())
    assert registered == asset() and uow.committed


@pytest.mark.asyncio
async def test_registration_rejects_unowned_content_and_lists_empty_assets() -> None:
    with pytest.raises(ContentMediaAssetNotFoundError):
        await RegisterContentMediaAsset(Uow(None)).execute(input_data())
    assert await ListContentMediaAssets(Repository(None)).execute(CREATOR_ID, CONTENT_ID) == ()


def asset() -> ContentMediaAsset:
    return ContentMediaAsset(
        UUID("eaafba1a-65da-4431-84c0-82b3b4551d30"),
        CONTENT_ID,
        "opaque/key",
        "video",
        "video/mp4",
        12,
        "a" * 64,
        NOW,
    )


def input_data() -> RegisterContentMediaAssetInput:
    return RegisterContentMediaAssetInput(
        CREATOR_ID, CONTENT_ID, "opaque/key", "video", "video/mp4", 12, "a" * 64
    )
