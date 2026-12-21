"""Explicit transaction boundary for visual observation registration."""

from types import TracebackType

from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.content_visual_observations import (
    SqlAlchemyContentVisualObservationRepository,
)


class SqlAlchemyContentVisualObservationUnitOfWork:
    def __init__(self) -> None:
        self._session: AsyncSession | None = None
        self.visual_observations: SqlAlchemyContentVisualObservationRepository

    async def __aenter__(self) -> "SqlAlchemyContentVisualObservationUnitOfWork":
        self._session = SessionLocal()
        self.visual_observations = SqlAlchemyContentVisualObservationRepository(self._session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._session is not None:
            if exc_type is not None:
                await self._session.rollback()
            await self._session.close()
            self._session = None

    async def commit(self) -> None:
        if self._session is None:
            raise RuntimeError("unit of work is not active")
        await self._session.commit()
