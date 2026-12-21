"""Creator-scoped canonical outcome evidence for published content briefs."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.analytics.performance_evidence import (
    ContentPerformanceEvidenceNotFoundError,
    MetricEvidence,
)
from app.planning.content_briefs import ContentBrief
from app.planning.models import ContentBriefStatus


class ContentBriefOutcomeNotFoundError(Exception):
    """Raised when a brief is absent or outside the creator boundary."""


class ContentBriefOutcomeUnavailableError(Exception):
    """Raised when a brief has not yet been linked to published content."""


class ContentPerformanceEvidenceReader(Protocol):
    async def execute(
        self, creator_id: UUID, content_item_id: UUID
    ) -> tuple[MetricEvidence, ...]: ...


class ContentBriefOutcomeReadRepository(Protocol):
    async def get_for_creator(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBrief | None: ...


@dataclass(frozen=True)
class ContentBriefOutcomeEvidence:
    content_brief_id: UUID
    published_content_item_id: UUID
    metrics: tuple[MetricEvidence, ...]


class GetContentBriefOutcomeEvidence:
    """Compose an owned published brief with its canonical metric evidence."""

    def __init__(
        self,
        briefs: ContentBriefOutcomeReadRepository,
        evidence: ContentPerformanceEvidenceReader,
    ) -> None:
        self._briefs = briefs
        self._evidence = evidence

    async def execute(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBriefOutcomeEvidence:
        brief: ContentBrief | None = await self._briefs.get_for_creator(
            creator_id, content_brief_id
        )
        if brief is None:
            raise ContentBriefOutcomeNotFoundError
        if (
            brief.status != ContentBriefStatus.PUBLISHED.value
            or brief.published_content_item_id is None
        ):
            raise ContentBriefOutcomeUnavailableError
        try:
            metrics = await self._evidence.execute(creator_id, brief.published_content_item_id)
        except ContentPerformanceEvidenceNotFoundError as error:
            # A valid published brief must never disclose an inconsistent foreign content row.
            raise ContentBriefOutcomeNotFoundError from error
        return ContentBriefOutcomeEvidence(
            content_brief_id=brief.id,
            published_content_item_id=brief.published_content_item_id,
            metrics=metrics,
        )
