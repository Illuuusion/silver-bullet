"""SQLAlchemy persistence for creator-authored content brief outcome learnings."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.database import SessionLocal
from app.planning.content_brief_outcome_learnings import (
    ContentBriefOutcomeLearning,
    CreateContentBriefOutcomeLearningInput,
)
from app.planning.models import ContentBrief, ContentBriefOutcomeSnapshot
from app.planning.models import ContentBriefOutcomeLearning as LearningModel


class SqlAlchemyContentBriefOutcomeLearningRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
        data: CreateContentBriefOutcomeLearningInput,
    ) -> ContentBriefOutcomeLearning | None:
        snapshot = await self._session.scalar(
            select(ContentBriefOutcomeSnapshot.id)
            .join(
                ContentBrief,
                ContentBrief.id == ContentBriefOutcomeSnapshot.content_brief_id,
            )
            .where(
                ContentBrief.id == content_brief_id,
                ContentBrief.creator_id == creator_id,
                ContentBriefOutcomeSnapshot.id == data.outcome_snapshot_id,
                ContentBriefOutcomeSnapshot.creator_id == creator_id,
                ContentBriefOutcomeSnapshot.content_brief_id == content_brief_id,
            )
        )
        if snapshot is None:
            return None
        model = LearningModel(
            creator_id=creator_id,
            content_brief_id=content_brief_id,
            outcome_snapshot_id=snapshot,
            what_worked=data.what_worked,
            what_to_change=data.what_to_change,
        )
        self._session.add(model)
        await self._session.flush()
        return _learning(model)

    async def list_for_creator(
        self, creator_id: UUID, content_brief_id: UUID, limit: int
    ) -> tuple[ContentBriefOutcomeLearning, ...] | None:
        brief = await self._session.scalar(
            select(ContentBrief.id).where(
                ContentBrief.id == content_brief_id,
                ContentBrief.creator_id == creator_id,
            )
        )
        if brief is None:
            return None
        rows = list(
            await self._session.scalars(
                select(LearningModel)
                .where(
                    LearningModel.creator_id == creator_id,
                    LearningModel.content_brief_id == content_brief_id,
                )
                .order_by(LearningModel.created_at.desc(), LearningModel.id.desc())
                .limit(limit)
            )
        )
        return tuple(_learning(row) for row in rows)

    async def list_for_creator_feed(
        self,
        creator_id: UUID,
        limit: int,
    ) -> tuple[ContentBriefOutcomeLearning, ...]:
        rows = list(
            await self._session.scalars(
                select(LearningModel)
                .where(LearningModel.creator_id == creator_id)
                .order_by(LearningModel.created_at.desc(), LearningModel.id.desc())
                .limit(limit)
            )
        )
        return tuple(_learning(row) for row in rows)


class SqlAlchemyContentBriefOutcomeLearningReadRepository:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] = SessionLocal,
    ) -> None:
        self._session_factory = session_factory

    async def list_for_creator(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
        limit: int,
    ) -> tuple[ContentBriefOutcomeLearning, ...] | None:
        async with self._session_factory() as session:
            repository = SqlAlchemyContentBriefOutcomeLearningRepository(session)
            return await repository.list_for_creator(creator_id, content_brief_id, limit)

    async def list_for_creator_feed(
        self,
        creator_id: UUID,
        limit: int,
    ) -> tuple[ContentBriefOutcomeLearning, ...]:
        async with self._session_factory() as session:
            repository = SqlAlchemyContentBriefOutcomeLearningRepository(session)
            return await repository.list_for_creator_feed(creator_id, limit)


def _learning(model: LearningModel) -> ContentBriefOutcomeLearning:
    return ContentBriefOutcomeLearning(
        id=model.id,
        creator_id=model.creator_id,
        content_brief_id=model.content_brief_id,
        outcome_snapshot_id=model.outcome_snapshot_id,
        what_worked=model.what_worked,
        what_to_change=model.what_to_change,
        created_at=model.created_at,
    )
