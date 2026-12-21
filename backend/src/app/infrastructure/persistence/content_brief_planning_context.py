"""SQLAlchemy read adapter for safe content-brief planning provenance."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.creators.models import CreatorProfileBaseline
from app.infrastructure.database import SessionLocal
from app.planning.content_brief_outcome_learnings import ContentBriefOutcomeLearning
from app.planning.content_brief_planning_context import (
    ContentBriefPlanningContext,
    ContentBriefSourceProfileBaseline,
    ContentBriefSourceStrategyProposal,
)
from app.planning.content_briefs import ContentBrief
from app.planning.models import ContentBrief as ContentBriefModel
from app.planning.models import ContentBriefOutcomeLearning as ContentBriefOutcomeLearningModel
from app.planning.models import CreatorStrategyProposal as CreatorStrategyProposalModel


class SqlAlchemyContentBriefPlanningContextRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_for_creator(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
    ) -> ContentBriefPlanningContext | None:
        brief = await self._session.scalar(
            select(ContentBriefModel).where(
                ContentBriefModel.id == content_brief_id,
                ContentBriefModel.creator_id == creator_id,
            )
        )
        if brief is None:
            return None
        baseline = await self._session.scalar(
            select(CreatorProfileBaseline).where(
                CreatorProfileBaseline.id == brief.source_creator_profile_baseline_id,
                CreatorProfileBaseline.creator_id == creator_id,
            )
        )
        if baseline is None:
            return None

        learning: ContentBriefOutcomeLearning | None = None
        if brief.source_outcome_learning_id is not None:
            learning_model = await self._session.scalar(
                select(ContentBriefOutcomeLearningModel).where(
                    ContentBriefOutcomeLearningModel.id == brief.source_outcome_learning_id,
                    ContentBriefOutcomeLearningModel.creator_id == creator_id,
                )
            )
            if learning_model is None:
                return None
            learning = _learning(learning_model)

        proposal: ContentBriefSourceStrategyProposal | None = None
        if brief.source_strategy_proposal_id is not None:
            proposal_model = await self._session.scalar(
                select(CreatorStrategyProposalModel).where(
                    CreatorStrategyProposalModel.id == brief.source_strategy_proposal_id,
                    CreatorStrategyProposalModel.creator_id == creator_id,
                )
            )
            if proposal_model is None:
                return None
            proposal_baseline = await self._session.scalar(
                select(CreatorProfileBaseline.id).where(
                    CreatorProfileBaseline.id
                    == proposal_model.source_creator_profile_baseline_id,
                    CreatorProfileBaseline.creator_id == creator_id,
                )
            )
            if proposal_baseline is None:
                return None
            if proposal_model.source_outcome_learning_id is not None:
                proposal_learning = await self._session.scalar(
                    select(ContentBriefOutcomeLearningModel.id).where(
                        ContentBriefOutcomeLearningModel.id
                        == proposal_model.source_outcome_learning_id,
                        ContentBriefOutcomeLearningModel.creator_id == creator_id,
                    )
                )
                if proposal_learning is None:
                    return None
            proposal = _proposal(proposal_model)

        return ContentBriefPlanningContext(
            content_brief=_brief(brief),
            source_creator_profile_baseline=ContentBriefSourceProfileBaseline(
                id=baseline.id,
                version=baseline.version,
                schema_version=baseline.schema_version,
                created_at=baseline.created_at,
            ),
            source_outcome_learning=learning,
            source_strategy_proposal=proposal,
        )


class SqlAlchemyContentBriefPlanningContextReadRepository:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] = SessionLocal,
    ) -> None:
        self._session_factory = session_factory

    async def get_for_creator(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
    ) -> ContentBriefPlanningContext | None:
        async with self._session_factory() as session:
            return await SqlAlchemyContentBriefPlanningContextRepository(session).get_for_creator(
                creator_id,
                content_brief_id,
            )


def _brief(model: ContentBriefModel) -> ContentBrief:
    return ContentBrief(
        id=model.id,
        creator_id=model.creator_id,
        source_creator_profile_baseline_id=model.source_creator_profile_baseline_id,
        source_outcome_learning_id=model.source_outcome_learning_id,
        source_strategy_proposal_id=model.source_strategy_proposal_id,
        status=model.status,
        objective=model.objective,
        concept=model.concept,
        hook=model.hook,
        intended_content_format=model.intended_content_format,
        published_content_item_id=model.published_content_item_id,
        created_at=model.created_at,
    )


def _learning(model: ContentBriefOutcomeLearningModel) -> ContentBriefOutcomeLearning:
    return ContentBriefOutcomeLearning(
        id=model.id,
        creator_id=model.creator_id,
        content_brief_id=model.content_brief_id,
        outcome_snapshot_id=model.outcome_snapshot_id,
        what_worked=model.what_worked,
        what_to_change=model.what_to_change,
        created_at=model.created_at,
    )


def _proposal(model: CreatorStrategyProposalModel) -> ContentBriefSourceStrategyProposal:
    return ContentBriefSourceStrategyProposal(
        id=model.id,
        source_creator_profile_baseline_id=model.source_creator_profile_baseline_id,
        source_outcome_learning_id=model.source_outcome_learning_id,
        hypothesis=model.hypothesis,
        recommended_action=model.recommended_action,
        created_at=model.created_at,
    )
