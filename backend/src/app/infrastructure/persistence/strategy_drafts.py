"""SQLAlchemy persistence for immutable Strategy Draft artifacts."""

from typing import cast
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.strategy_proposals import proposal_from_model
from app.planning.models import CreatorStrategyProposal as ProposalModel
from app.planning.models import StrategyDraft as StrategyDraftModel
from app.planning.strategy_drafts import (
    STRATEGY_DRAFT_PROMPT_VERSION,
    STRATEGY_DRAFT_SCHEMA_VERSION,
    StrategyDraft,
    StrategyDraftGenerationResult,
)


class SqlAlchemyStrategyDraftRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_proposal_for_generation(self, creator_id: UUID, strategy_proposal_id: UUID):
        model = await self._session.scalar(
            select(ProposalModel)
            .where(ProposalModel.id == strategy_proposal_id, ProposalModel.creator_id == creator_id)
        )
        return None if model is None else proposal_from_model(model)

    async def create(
        self, creator_id: UUID, strategy_proposal_id: UUID, result: StrategyDraftGenerationResult
    ) -> StrategyDraft | None:
        proposal = await self._session.scalar(
            select(ProposalModel)
            .where(ProposalModel.id == strategy_proposal_id, ProposalModel.creator_id == creator_id)
            .with_for_update()
        )
        if proposal is None:
            return None
        latest_version = cast(
            int,
            (
                await self._session.scalar(
                    select(func.coalesce(func.max(StrategyDraftModel.version), 0)).where(
                        StrategyDraftModel.strategy_proposal_id == strategy_proposal_id
                    )
                )
            ),
        )
        version = latest_version + 1
        model = StrategyDraftModel(
            creator_id=creator_id,
            strategy_proposal_id=strategy_proposal_id,
            version=version,
            model_provider=result.model_provider,
            model_name=result.model_name,
            prompt_version=STRATEGY_DRAFT_PROMPT_VERSION,
            output_schema_version=STRATEGY_DRAFT_SCHEMA_VERSION,
            output=result.output.model_dump(mode="json"),
        )
        self._session.add(model)
        await self._session.flush()
        return _draft(model)


class SqlAlchemyStrategyDraftReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def get_latest_for_creator(
        self, creator_id: UUID, strategy_proposal_id: UUID
    ) -> StrategyDraft | None:
        async with self._session_factory() as session:
            model = await session.scalar(
                select(StrategyDraftModel)
                .where(
                    StrategyDraftModel.creator_id == creator_id,
                    StrategyDraftModel.strategy_proposal_id == strategy_proposal_id,
                )
                .order_by(StrategyDraftModel.version.desc())
                .limit(1)
            )
            return None if model is None else _draft(model)


def _draft(model: StrategyDraftModel) -> StrategyDraft:
    from app.planning.strategy_drafts import strategy_draft_output_adapter

    return StrategyDraft(
        id=model.id,
        creator_id=model.creator_id,
        strategy_proposal_id=model.strategy_proposal_id,
        version=model.version,
        model_provider=model.model_provider,
        model_name=model.model_name,
        prompt_version=model.prompt_version,
        output_schema_version=model.output_schema_version,
        output=strategy_draft_output_adapter.validate_python(model.output),
        created_at=model.created_at,
    )
