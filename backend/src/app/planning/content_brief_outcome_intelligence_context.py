"""Deterministic content intelligence context for one owned published brief."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.analytics.content_intelligence_context import (
    ContentIntelligenceContext,
    ContentIntelligenceContextNotFoundError,
)
from app.planning.content_brief_outcome_evidence import (
    ContentBriefOutcomeNotFoundError,
    ContentBriefOutcomeReadRepository,
    ContentBriefOutcomeUnavailableError,
)
from app.planning.models import ContentBriefStatus


class ContentIntelligenceContextReader(Protocol):
    async def execute(
        self, creator_id: UUID, content_item_id: UUID
    ) -> ContentIntelligenceContext: ...


@dataclass(frozen=True)
class ContentBriefOutcomeIntelligenceContext:
    content_brief_id: UUID
    published_content_item_id: UUID
    context: ContentIntelligenceContext


class GetContentBriefOutcomeIntelligenceContext:
    """Compose an owned published brief with existing deterministic content context."""

    def __init__(
        self,
        briefs: ContentBriefOutcomeReadRepository,
        context: ContentIntelligenceContextReader,
    ) -> None:
        self._briefs = briefs
        self._context = context

    async def execute(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBriefOutcomeIntelligenceContext:
        brief = await self._briefs.get_for_creator(creator_id, content_brief_id)
        if brief is None:
            raise ContentBriefOutcomeNotFoundError
        if brief.status != ContentBriefStatus.PUBLISHED.value:
            raise ContentBriefOutcomeUnavailableError
        if brief.published_content_item_id is None:
            raise ContentBriefOutcomeNotFoundError
        try:
            context = await self._context.execute(creator_id, brief.published_content_item_id)
        except ContentIntelligenceContextNotFoundError as error:
            raise ContentBriefOutcomeNotFoundError from error
        return ContentBriefOutcomeIntelligenceContext(
            content_brief_id=brief.id,
            published_content_item_id=brief.published_content_item_id,
            context=context,
        )
