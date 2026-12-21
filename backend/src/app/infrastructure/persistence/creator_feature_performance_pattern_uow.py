"""Transaction boundary for immutable creator feature/performance patterns."""

from types import TracebackType

from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.creator_feature_performance_patterns import (
    SqlAlchemyCreatorFeaturePerformancePatternRepository,
)


class SqlAlchemyCreatorFeaturePerformancePatternUnitOfWork:
    def __init__(self) -> None:
        self._session: AsyncSession | None = None
        self.creator_feature_performance_patterns: (
            SqlAlchemyCreatorFeaturePerformancePatternRepository
        )

    async def __aenter__(self) -> "SqlAlchemyCreatorFeaturePerformancePatternUnitOfWork":
        self._session = SessionLocal()
        repository_class = SqlAlchemyCreatorFeaturePerformancePatternRepository
        self.creator_feature_performance_patterns = repository_class(self._session)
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
