"""Provider-neutral planning provenance for one creator-owned content brief."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.planning.content_brief_outcome_learnings import ContentBriefOutcomeLearning
from app.planning.content_briefs import ContentBrief, ContentBriefNotFoundError


@dataclass(frozen=True)
class ContentBriefSourceProfileBaseline:
    id: UUID
    version: int
    schema_version: str
    created_at: datetime


@dataclass(frozen=True)
class ContentBriefSourceStrategyProposal:
    id: UUID
    source_creator_profile_baseline_id: UUID
    source_outcome_learning_id: UUID | None
    hypothesis: str
    recommended_action: str
    created_at: datetime


@dataclass(frozen=True)
class ContentBriefPlanningContext:
    content_brief: ContentBrief
    source_creator_profile_baseline: ContentBriefSourceProfileBaseline
    source_outcome_learning: ContentBriefOutcomeLearning | None
    source_strategy_proposal: ContentBriefSourceStrategyProposal | None


class ContentBriefPlanningContextRepository(Protocol):
    async def get_for_creator(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
    ) -> ContentBriefPlanningContext | None: ...


class GetContentBriefPlanningContext:
    def __init__(self, repository: ContentBriefPlanningContextRepository) -> None:
        self._repository = repository

    async def execute(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
    ) -> ContentBriefPlanningContext:
        context = await self._repository.get_for_creator(creator_id, content_brief_id)
        if context is None:
            raise ContentBriefNotFoundError
        return context
