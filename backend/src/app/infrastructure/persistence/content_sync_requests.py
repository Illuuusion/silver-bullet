"""SQLAlchemy transaction adapter for durable page-sync request intents."""

from types import TracebackType
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.social_content import SqlAlchemySocialAccountRepository
from app.social.application.content_sync_requests import RequestContentPageSyncInput
from app.social.application.errors import PersistenceConflictError
from app.workflows.content_page_sync import SyncSocialAccountContentPageWorkflowInput
from app.workflows.outbox import ContentPageSyncOutboxWriter


class SqlAlchemyContentPageSyncRequestUnitOfWork:
    """Owns account validation and an outbox write in one explicit transaction."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory
        self._session: AsyncSession | None = None

    async def __aenter__(self) -> "SqlAlchemyContentPageSyncRequestUnitOfWork":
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

    async def enqueue_content_page_sync(self, data: RequestContentPageSyncInput) -> UUID:
        if self._session is None:
            raise RuntimeError("Unit of work has not been entered")
        workflow_input = SyncSocialAccountContentPageWorkflowInput(
            creator_id=data.creator_id,
            social_account_id=data.social_account_id,
            cursor=data.cursor,
            page_size=data.page_size,
        )
        return await ContentPageSyncOutboxWriter().write_or_get_in_session(
            self._session, workflow_input
        )

    async def commit(self) -> None:
        if self._session is None:
            raise RuntimeError("Unit of work has not been entered")
        try:
            await self._session.commit()
        except SQLAlchemyError as error:
            await self._session.rollback()
            raise PersistenceConflictError(
                "Could not queue content page synchronization"
            ) from error

    async def rollback(self) -> None:
        if self._session is not None:
            await self._session.rollback()
