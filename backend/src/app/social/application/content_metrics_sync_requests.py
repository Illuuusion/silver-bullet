"""Provider-neutral enqueue use case for bounded account metrics synchronization."""

from dataclasses import dataclass
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from app.social.application.content_sync_requests import (
    ContentPageSyncRequestSocialAccountRepository,
)
from app.social.application.initial_content_sync_requests import InitialContentSyncRequestError

MAX_CONTENT_METRICS_SYNC_ITEMS = 50


@dataclass(frozen=True, kw_only=True)
class RequestContentMetricsSyncInput:
    creator_id: UUID
    social_account_id: UUID
    max_items: int = 20


@dataclass(frozen=True, kw_only=True)
class ContentMetricsSyncRequestResult:
    outbox_event_id: UUID
    social_account_id: UUID
    status: str = "queued"


class ContentMetricsSyncRequestUnitOfWork(Protocol):
    @property
    def social_accounts(self) -> ContentPageSyncRequestSocialAccountRepository: ...

    async def enqueue_content_metrics_sync(self, data: RequestContentMetricsSyncInput) -> UUID: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...
    async def commit(self) -> None: ...


class RequestContentMetricsSync:
    def __init__(self, unit_of_work: ContentMetricsSyncRequestUnitOfWork) -> None:
        self._unit_of_work = unit_of_work

    async def execute(
        self, data: RequestContentMetricsSyncInput
    ) -> ContentMetricsSyncRequestResult:
        if not 1 <= data.max_items <= MAX_CONTENT_METRICS_SYNC_ITEMS:
            raise InitialContentSyncRequestError("invalid_max_items")
        async with self._unit_of_work:
            account = await self._unit_of_work.social_accounts.find_by_id(data.social_account_id)
            if account is None:
                raise InitialContentSyncRequestError("social_account_not_found")
            if account.creator_id != data.creator_id:
                raise InitialContentSyncRequestError("social_account_not_owned")
            event_id = await self._unit_of_work.enqueue_content_metrics_sync(data)
            await self._unit_of_work.commit()
        return ContentMetricsSyncRequestResult(
            outbox_event_id=event_id, social_account_id=data.social_account_id
        )
