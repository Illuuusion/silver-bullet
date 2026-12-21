"""Provider-neutral immutable canonical content media metadata."""

from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID


@dataclass(frozen=True)
class ContentMediaAsset:
    id: UUID
    content_item_id: UUID
    storage_key: str
    media_kind: str
    content_type: str
    byte_size: int
    sha256: str
    created_at: datetime


@dataclass(frozen=True)
class RegisterContentMediaAssetInput:
    creator_id: UUID
    content_item_id: UUID
    storage_key: str
    media_kind: str
    content_type: str
    byte_size: int
    sha256: str


class ContentMediaAssetNotFoundError(Exception):
    """Raised when a content item is missing or not creator-owned."""


class ContentMediaAssetRepository(Protocol):
    async def register(
        self, input_data: RegisterContentMediaAssetInput
    ) -> ContentMediaAsset | None: ...


class ContentMediaAssetReadRepository(Protocol):
    async def list_for_creator(
        self, creator_id: UUID, content_item_id: UUID
    ) -> tuple[ContentMediaAsset, ...] | None: ...


class ContentMediaAssetUnitOfWork(Protocol):
    @property
    def content_media_assets(self) -> ContentMediaAssetRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...


class RegisterContentMediaAsset:
    def __init__(self, unit_of_work: ContentMediaAssetUnitOfWork) -> None:
        self._unit_of_work = unit_of_work

    async def execute(self, input_data: RegisterContentMediaAssetInput) -> ContentMediaAsset:
        async with self._unit_of_work:
            asset = await self._unit_of_work.content_media_assets.register(input_data)
            if asset is None:
                raise ContentMediaAssetNotFoundError
            await self._unit_of_work.commit()
        return asset


class ListContentMediaAssets:
    def __init__(self, repository: ContentMediaAssetReadRepository) -> None:
        self._repository = repository

    async def execute(
        self, creator_id: UUID, content_item_id: UUID
    ) -> tuple[ContentMediaAsset, ...]:
        assets = await self._repository.list_for_creator(creator_id, content_item_id)
        if assets is None:
            raise ContentMediaAssetNotFoundError
        return assets
