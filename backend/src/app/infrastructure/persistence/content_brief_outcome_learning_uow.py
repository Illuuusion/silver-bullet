"""Explicit transaction boundary for outcome-learning writes and reads."""

from types import TracebackType

from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.content_brief_outcome_learnings import (
    SqlAlchemyContentBriefOutcomeLearningRepository,
)


class SqlAlchemyContentBriefOutcomeLearningUnitOfWork:
    def __init__(self) -> None:
        self._session: AsyncSession | None = None
        self.content_brief_outcome_learnings: SqlAlchemyContentBriefOutcomeLearningRepository

    async def __aenter__(self) -> "SqlAlchemyContentBriefOutcomeLearningUnitOfWork":
        self._session = SessionLocal()
        self.content_brief_outcome_learnings = SqlAlchemyContentBriefOutcomeLearningRepository(
            self._session
        )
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
