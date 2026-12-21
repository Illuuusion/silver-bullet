"""SQLAlchemy repositories and explicit UoW for creator-owned content briefs."""

from types import TracebackType
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.models import ContentItem
from app.creators.models import CreatorProfileBaseline
from app.infrastructure.database import SessionLocal
from app.planning.content_briefs import (
    ContentBrief,
    ContentBriefLineageMismatchError,
    ContentBriefPublicationConflictError,
    CreateContentBriefInput,
)
from app.planning.models import ContentBrief as ContentBriefModel
from app.planning.models import (
    ContentBriefOutcomeLearning,
    ContentBriefStatus,
    CreatorStrategyProposal,
)
from app.social.models import SocialAccount


class SqlAlchemyContentBriefRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, creator_id: UUID, data: CreateContentBriefInput) -> ContentBrief | None:
        baseline_id = await self._session.scalar(
            select(CreatorProfileBaseline.id).where(
                CreatorProfileBaseline.id == data.source_creator_profile_baseline_id,
                CreatorProfileBaseline.creator_id == creator_id,
            )
        )
        if baseline_id is None:
            return None
        source_outcome_learning_id = data.source_outcome_learning_id
        if source_outcome_learning_id is not None:
            source_outcome_learning_id = await self._session.scalar(
                select(ContentBriefOutcomeLearning.id).where(
                    ContentBriefOutcomeLearning.id == source_outcome_learning_id,
                    ContentBriefOutcomeLearning.creator_id == creator_id,
                )
            )
            if source_outcome_learning_id is None:
                return None
        source_strategy_proposal_id = data.source_strategy_proposal_id
        if source_strategy_proposal_id is not None:
            source_strategy_proposal = await self._session.scalar(
                select(CreatorStrategyProposal).where(
                    CreatorStrategyProposal.id == source_strategy_proposal_id,
                    CreatorStrategyProposal.creator_id == creator_id,
                )
            )
            if source_strategy_proposal is None:
                return None
            if (
                source_strategy_proposal.source_creator_profile_baseline_id != baseline_id
                or source_strategy_proposal.source_outcome_learning_id
                != source_outcome_learning_id
            ):
                raise ContentBriefLineageMismatchError
        model = ContentBriefModel(
            creator_id=creator_id,
            source_creator_profile_baseline_id=baseline_id,
            source_outcome_learning_id=source_outcome_learning_id,
            source_strategy_proposal_id=source_strategy_proposal_id,
            status=ContentBriefStatus.DRAFT.value,
            objective=data.objective,
            concept=data.concept,
            hook=data.hook,
            intended_content_format=data.intended_content_format,
        )
        self._session.add(model)
        await self._session.flush()
        return _brief(model)

    async def mark_ready(self, creator_id: UUID, content_brief_id: UUID) -> ContentBrief | None:
        model = await self._session.scalar(
            select(ContentBriefModel)
            .where(
                ContentBriefModel.id == content_brief_id,
                ContentBriefModel.creator_id == creator_id,
            )
            .with_for_update()
        )
        if model is None:
            return None
        if model.status == ContentBriefStatus.DRAFT.value:
            model.status = ContentBriefStatus.READY.value
            await self._session.flush()
        return _brief(model)

    async def mark_published(
        self, creator_id: UUID, content_brief_id: UUID, content_item_id: UUID
    ) -> ContentBrief | None:
        model = await self._session.scalar(
            select(ContentBriefModel)
            .where(
                ContentBriefModel.id == content_brief_id,
                ContentBriefModel.creator_id == creator_id,
            )
            .with_for_update()
        )
        if model is None:
            return None
        if model.status == ContentBriefStatus.PUBLISHED.value:
            if model.published_content_item_id == content_item_id:
                return _brief(model)
            raise ContentBriefPublicationConflictError("already_published")
        if model.status != ContentBriefStatus.READY.value:
            raise ContentBriefPublicationConflictError("not_ready")
        owned_content_item_id = await self._session.scalar(
            select(ContentItem.id)
            .join(SocialAccount, ContentItem.social_account_id == SocialAccount.id)
            .where(ContentItem.id == content_item_id, SocialAccount.creator_id == creator_id)
        )
        if owned_content_item_id is None:
            return None
        model.status = ContentBriefStatus.PUBLISHED.value
        model.published_content_item_id = owned_content_item_id
        await self._session.flush()
        return _brief(model)

    async def list_for_creator(self, creator_id: UUID, limit: int) -> tuple[ContentBrief, ...]:
        models = list(
            await self._session.scalars(
                select(ContentBriefModel)
                .where(ContentBriefModel.creator_id == creator_id)
                .order_by(ContentBriefModel.created_at.desc(), ContentBriefModel.id.desc())
                .limit(limit)
            )
        )
        return tuple(_brief(model) for model in models)

    async def get_for_creator(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBrief | None:
        model = await self._session.scalar(
            select(ContentBriefModel).where(
                ContentBriefModel.id == content_brief_id,
                ContentBriefModel.creator_id == creator_id,
            )
        )
        return None if model is None else _brief(model)


class SqlAlchemyContentBriefReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def list_for_creator(self, creator_id: UUID, limit: int) -> tuple[ContentBrief, ...]:
        async with self._session_factory() as session:
            repository = SqlAlchemyContentBriefRepository(session)
            return await repository.list_for_creator(creator_id, limit)

    async def get_for_creator(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBrief | None:
        async with self._session_factory() as session:
            repository = SqlAlchemyContentBriefRepository(session)
            return await repository.get_for_creator(creator_id, content_brief_id)


class SqlAlchemyContentBriefUnitOfWork:
    def __init__(self) -> None:
        self._session: AsyncSession | None = None
        self.content_briefs: SqlAlchemyContentBriefRepository

    async def __aenter__(self) -> "SqlAlchemyContentBriefUnitOfWork":
        self._session = SessionLocal()
        self.content_briefs = SqlAlchemyContentBriefRepository(self._session)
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


def _brief(model: ContentBriefModel) -> ContentBrief:
    return ContentBrief(
        id=model.id,
        creator_id=model.creator_id,
        source_creator_profile_baseline_id=model.source_creator_profile_baseline_id,
        source_outcome_learning_id=model.source_outcome_learning_id,
        source_strategy_proposal_id=model.source_strategy_proposal_id,
        source_decision_id=model.source_decision_id,
        version=model.version,
        status=model.status,
        objective=model.objective,
        concept=model.concept,
        hook=model.hook,
        intended_content_format=model.intended_content_format,
        published_content_item_id=model.published_content_item_id,
        created_at=model.created_at,
    )
