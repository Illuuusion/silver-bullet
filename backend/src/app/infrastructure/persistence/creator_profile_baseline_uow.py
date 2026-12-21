"""Explicit transaction boundary for creator profile baseline construction."""

from types import TracebackType

from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.creator_profile_baselines import (
    SqlAlchemyCreatorProfileBaselineRepository,
)


class SqlAlchemyCreatorProfileBaselineUnitOfWork:
    def __init__(self) -> None:
        self._session: AsyncSession | None = None
        self.creator_profile_baselines: SqlAlchemyCreatorProfileBaselineRepository

    async def __aenter__(self) -> "SqlAlchemyCreatorProfileBaselineUnitOfWork":
        self._session = SessionLocal()
        self.creator_profile_baselines = SqlAlchemyCreatorProfileBaselineRepository(self._session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._session is None:
            return
        if exc_type is not None:
            await self._session.rollback()
        await self._session.close()
        self._session = None

    async def commit(self) -> None:
        if self._session is None:
            raise RuntimeError("unit of work is not active")
        await self._session.commit()
