"""Immutable deterministic outcome snapshots for published content briefs."""

from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from app.analytics.content_intelligence_context import (
    ContentIntelligenceContext,
    ContentIntelligenceContextNotFoundError,
)
from app.analytics.performance_evidence import MetricEvidence
from app.planning.models import ContentBriefStatus

CONTENT_BRIEF_OUTCOME_SNAPSHOT_SCHEMA_VERSION = "2"


class ContentBriefOutcomeSnapshotNotFoundError(Exception):
    """Raised when a brief or its latest snapshot is absent or unowned."""


class ContentBriefOutcomeSnapshotUnavailableError(Exception):
    """Raised when the brief has not been published."""


@dataclass(frozen=True)
class LockedContentBrief:
    status: str
    published_content_item_id: UUID | None


@dataclass(frozen=True)
class ContentBriefOutcomeSnapshot:
    id: UUID
    creator_id: UUID
    content_brief_id: UUID
    published_content_item_id: UUID
    version: int
    schema_version: str
    metrics: tuple[MetricEvidence, ...]
    created_at: datetime
    content_intelligence_context: ContentIntelligenceContext | None = None


class ContentIntelligenceContextReader(Protocol):
    async def execute(
        self, creator_id: UUID, content_item_id: UUID
    ) -> ContentIntelligenceContext: ...


class ContentBriefOutcomeSnapshotRepository(Protocol):
    async def lock_published_brief(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> LockedContentBrief | None: ...

    async def next_version(self, content_brief_id: UUID) -> int: ...

    async def create(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
        published_content_item_id: UUID,
        version: int,
        schema_version: str,
        evidence: dict[str, object],
    ) -> ContentBriefOutcomeSnapshot: ...


class ContentBriefOutcomeSnapshotReadRepository(Protocol):
    async def latest(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBriefOutcomeSnapshot | None: ...


class ContentBriefOutcomeSnapshotUnitOfWork(Protocol):
    @property
    def content_brief_outcome_snapshots(self) -> ContentBriefOutcomeSnapshotRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...


class CaptureContentBriefOutcomeSnapshot:
    def __init__(
        self,
        context: ContentIntelligenceContextReader,
        unit_of_work: ContentBriefOutcomeSnapshotUnitOfWork,
    ) -> None:
        self._context = context
        self._unit_of_work = unit_of_work

    async def execute(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBriefOutcomeSnapshot:
        async with self._unit_of_work:
            repository = self._unit_of_work.content_brief_outcome_snapshots
            brief = await repository.lock_published_brief(creator_id, content_brief_id)
            if brief is None:
                raise ContentBriefOutcomeSnapshotNotFoundError
            if brief.status != ContentBriefStatus.PUBLISHED.value:
                raise ContentBriefOutcomeSnapshotUnavailableError
            if brief.published_content_item_id is None:
                raise ContentBriefOutcomeSnapshotNotFoundError
            content_item_id = brief.published_content_item_id
            try:
                context = await self._context.execute(creator_id, content_item_id)
            except ContentIntelligenceContextNotFoundError as error:
                raise ContentBriefOutcomeSnapshotNotFoundError from error
            snapshot = await repository.create(
                creator_id,
                content_brief_id,
                content_item_id,
                await repository.next_version(content_brief_id),
                CONTENT_BRIEF_OUTCOME_SNAPSHOT_SCHEMA_VERSION,
                evidence_payload(context),
            )
            await self._unit_of_work.commit()
        return snapshot


class GetLatestContentBriefOutcomeSnapshot:
    def __init__(self, repository: ContentBriefOutcomeSnapshotReadRepository) -> None:
        self._repository = repository

    async def execute(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBriefOutcomeSnapshot | None:
        return await self._repository.latest(creator_id, content_brief_id)


def evidence_payload(context: ContentIntelligenceContext) -> dict[str, object]:
    return {
        "schema_version": CONTENT_BRIEF_OUTCOME_SNAPSHOT_SCHEMA_VERSION,
        "metrics": [
            {
                "metric_name": metric.metric_name,
                "first_value": str(metric.first_value),
                "first_observed_at": metric.first_observed_at.isoformat(),
                "latest_value": str(metric.latest_value),
                "latest_observed_at": metric.latest_observed_at.isoformat(),
                "absolute_change": str(metric.absolute_change),
                "observation_count": metric.observation_count,
            }
            for metric in context.metrics
        ],
        "content_intelligence_context": {
            "published_content_item_id": str(context.content_item_id),
            "latest_feature_baseline": (
                None
                if context.latest_feature_baseline is None
                else {
                    "id": str(context.latest_feature_baseline.id),
                    "version": context.latest_feature_baseline.version,
                    "schema_version": context.latest_feature_baseline.schema_version,
                    "features": context.latest_feature_baseline.features,
                    "created_at": context.latest_feature_baseline.created_at.isoformat(),
                }
            ),
            "transcript_evidence": context.transcript_evidence.__dict__,
            "visual_observation_evidence": context.visual_observation_evidence.__dict__,
        },
    }
