"""Provider-neutral request path for bounded initial account content synchronization."""

from dataclasses import dataclass
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from app.social.application.content_sync_requests import (
    MAX_CONTENT_PAGE_SIZE,
    ContentPageSyncRequestSocialAccountRepository,
)

DEFAULT_INITIAL_SYNC_MAX_PAGES = 10
MAX_INITIAL_SYNC_MAX_PAGES = 100


@dataclass(frozen=True, kw_only=True)
class RequestInitialContentSyncInput:
    creator_id: UUID
    social_account_id: UUID
    page_size: int | None = None
    max_pages: int = DEFAULT_INITIAL_SYNC_MAX_PAGES


@dataclass(frozen=True, kw_only=True)
class InitialContentSyncRequestResult:
    outbox_event_id: UUID
    social_account_id: UUID
    status: str = "queued"


class InitialContentSyncRequestError(Exception):
    """A safe, actionable failure when queueing an initial content synchronization."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(f"Initial content sync request failed: {kind}")


class InitialContentSyncRequestUnitOfWork(Protocol):
    @property
    def social_accounts(self) -> ContentPageSyncRequestSocialAccountRepository: ...

    async def enqueue_initial_content_sync(self, data: RequestInitialContentSyncInput) -> UUID: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class RequestInitialContentSync:
    """Validate creator ownership then record a bounded durable initial-sync intent."""

    def __init__(self, unit_of_work: InitialContentSyncRequestUnitOfWork) -> None:
        self._unit_of_work = unit_of_work

    async def execute(
        self, data: RequestInitialContentSyncInput
    ) -> InitialContentSyncRequestResult:
        if data.page_size is not None and not 1 <= data.page_size <= MAX_CONTENT_PAGE_SIZE:
            raise InitialContentSyncRequestError("invalid_page_size")
        if not 1 <= data.max_pages <= MAX_INITIAL_SYNC_MAX_PAGES:
            raise InitialContentSyncRequestError("invalid_max_pages")

        async with self._unit_of_work:
            account = await self._unit_of_work.social_accounts.find_by_id(data.social_account_id)
            if account is None:
                raise InitialContentSyncRequestError("social_account_not_found")
            if account.creator_id != data.creator_id:
                raise InitialContentSyncRequestError("social_account_not_owned")
            event_id = await self._unit_of_work.enqueue_initial_content_sync(data)
            await self._unit_of_work.commit()

        return InitialContentSyncRequestResult(
            outbox_event_id=event_id,
            social_account_id=data.social_account_id,
        )
