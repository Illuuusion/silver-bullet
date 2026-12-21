"""SQLAlchemy transaction adapter for bounded initial content-sync request intents."""

from types import TracebackType
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.social_content import SqlAlchemySocialAccountRepository
from app.social.application.content_metrics_sync_requests import RequestContentMetricsSyncInput
from app.social.application.errors import PersistenceConflictError
from app.social.application.incremental_content_sync_requests import (
    RequestIncrementalContentSyncInput,
)
from app.social.application.initial_content_sync_requests import RequestInitialContentSyncInput
from app.workflows.content_metrics_sync import SyncSocialAccountContentMetricsWorkflowInput
from app.workflows.incremental_content_sync import IncrementalSocialAccountContentSyncWorkflowInput
from app.workflows.initial_content_sync import InitialSocialAccountContentSyncWorkflowInput
from app.workflows.outbox import (
    ContentMetricsSyncOutboxWriter,
    IncrementalContentSyncOutboxWriter,
    InitialContentSyncOutboxWriter,
)


class SqlAlchemyInitialContentSyncRequestUnitOfWork:
    """Owns account validation and an initial-sync outbox write in one transaction."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory
        self._session: AsyncSession | None = None

    async def __aenter__(self) -> "SqlAlchemyInitialContentSyncRequestUnitOfWork":
        self._session = self._session_factory()
        self.social_accounts = SqlAlchemySocialAccountRepository(self._session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is not None:
            await self.rollback()
        if self._session is not None:
            await self._session.close()

    async def enqueue_initial_content_sync(self, data: RequestInitialContentSyncInput) -> UUID:
        if self._session is None:
            raise RuntimeError("Unit of work has not been entered")
        workflow_input = InitialSocialAccountContentSyncWorkflowInput(
            creator_id=data.creator_id,
            social_account_id=data.social_account_id,
            page_size=data.page_size,
            max_pages=data.max_pages,
        )
        return await InitialContentSyncOutboxWriter().write_or_get_in_session(
            self._session, workflow_input
        )

    async def enqueue_incremental_content_sync(
        self, data: RequestIncrementalContentSyncInput
    ) -> UUID:
        if self._session is None:
            raise RuntimeError("Unit of work has not been entered")
        return await IncrementalContentSyncOutboxWriter().write_or_get_in_session(
            self._session,
            IncrementalSocialAccountContentSyncWorkflowInput(
                creator_id=data.creator_id,
                social_account_id=data.social_account_id,
                page_size=data.page_size,
                max_pages=data.max_pages,
            ),
        )

    async def enqueue_content_metrics_sync(self, data: RequestContentMetricsSyncInput) -> UUID:
        if self._session is None:
            raise RuntimeError("Unit of work has not been entered")
        return await ContentMetricsSyncOutboxWriter().write_or_get_in_session(
            self._session,
            SyncSocialAccountContentMetricsWorkflowInput(
                creator_id=data.creator_id,
                social_account_id=data.social_account_id,
                max_items=data.max_items,
            ),
        )

    async def commit(self) -> None:
        if self._session is None:
            raise RuntimeError("Unit of work has not been entered")
        try:
            await self._session.commit()
        except SQLAlchemyError as error:
            await self._session.rollback()
            raise PersistenceConflictError(
                "Could not queue initial content synchronization"
            ) from error

    async def rollback(self) -> None:
        if self._session is not None:
            await self._session.rollback()
