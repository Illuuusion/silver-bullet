"""Ports used by provider-neutral page-based content synchronization."""

from collections.abc import Iterable
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from app.social.application.connection_dtos import ConnectionRecord
from app.social.application.content_listing_dtos import ContentPage
from app.social.application.dtos import SocialAccountRecord
from app.social.application.ports import (
    ContentItemRepository,
    ProviderPayloadRepository,
)


class ContentMediaReferenceRepository(Protocol):
    async def acquire_reference_slots(self, slots: Iterable[tuple[UUID, str]]) -> None: ...

    async def upsert_reference(
        self,
        content_item_id: UUID,
        media_kind: str,
        source_url: str,
        *,
        slot_lock_held: bool = False,
        acquire: bool = True,
    ) -> None: ...


class ContentListingProvider(Protocol):
    @property
    def provider(self) -> str: ...

    async def list_content_page(
        self,
        access_token: str,
        provider_account_id: str,
        *,
        cursor: str | None,
        page_size: int | None,
    ) -> ContentPage: ...


class ContentSyncSocialAccountRepository(Protocol):
    async def find_by_id(self, social_account_id: UUID) -> SocialAccountRecord | None: ...


class ContentSyncConnectionRepository(Protocol):
    async def find_active_by_social_account(
        self, creator_id: UUID, provider: str, social_account_id: UUID
    ) -> ConnectionRecord | None: ...


class ContentSyncUnitOfWork(Protocol):
    @property
    def social_accounts(self) -> ContentSyncSocialAccountRepository: ...

    @property
    def connections(self) -> ContentSyncConnectionRepository: ...

    @property
    def content_items(self) -> ContentItemRepository: ...

    @property
    def provider_payloads(self) -> ProviderPayloadRepository: ...

    @property
    def content_media_references(self) -> ContentMediaReferenceRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...
