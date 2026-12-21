"""Provider-neutral request path for durable one-page content synchronization."""

from dataclasses import dataclass
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from app.social.application.dtos import SocialAccountRecord

MAX_CONTENT_PAGE_SIZE = 100


@dataclass(frozen=True, kw_only=True)
class RequestContentPageSyncInput:
    creator_id: UUID
    social_account_id: UUID
    cursor: str | None = None
    page_size: int | None = None


@dataclass(frozen=True, kw_only=True)
class ContentPageSyncRequestResult:
    outbox_event_id: UUID
    social_account_id: UUID
    status: str = "queued"


class ContentPageSyncRequestError(Exception):
    """A safe, actionable failure when queueing a content-page synchronization."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(f"Content page sync request failed: {kind}")


class ContentPageSyncRequestSocialAccountRepository(Protocol):
    async def find_by_id(self, social_account_id: UUID) -> SocialAccountRecord | None: ...


class ContentPageSyncRequestUnitOfWork(Protocol):
    @property
    def social_accounts(self) -> ContentPageSyncRequestSocialAccountRepository: ...

    async def enqueue_content_page_sync(self, data: RequestContentPageSyncInput) -> UUID: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class RequestContentPageSync:
    """Validate ownership then transactionally record an asynchronous page-sync intent."""

    def __init__(self, unit_of_work: ContentPageSyncRequestUnitOfWork) -> None:
        self._unit_of_work = unit_of_work

    async def execute(
        self, data: RequestContentPageSyncInput
    ) -> ContentPageSyncRequestResult:
        if data.page_size is not None and not 1 <= data.page_size <= MAX_CONTENT_PAGE_SIZE:
            raise ContentPageSyncRequestError("invalid_page_size")

        async with self._unit_of_work:
            account = await self._unit_of_work.social_accounts.find_by_id(data.social_account_id)
            if account is None:
                raise ContentPageSyncRequestError("social_account_not_found")
            if account.creator_id != data.creator_id:
                raise ContentPageSyncRequestError("social_account_not_owned")
            event_id = await self._unit_of_work.enqueue_content_page_sync(data)
            await self._unit_of_work.commit()

        return ContentPageSyncRequestResult(
            outbox_event_id=event_id,
            social_account_id=data.social_account_id,
        )
