"""Creator-authored planning learnings grounded in immutable outcome snapshots."""

from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

MAX_OUTCOME_LEARNINGS_PAGE_SIZE = 100
MAX_OUTCOME_LEARNING_FIELD_LENGTH = 1000


@dataclass(frozen=True)
class CreateContentBriefOutcomeLearningInput:
    outcome_snapshot_id: UUID
    what_worked: str
    what_to_change: str


@dataclass(frozen=True)
class ContentBriefOutcomeLearning:
    id: UUID
    creator_id: UUID
    content_brief_id: UUID
    outcome_snapshot_id: UUID
    what_worked: str
    what_to_change: str
    created_at: datetime


class ContentBriefOutcomeLearningNotFoundError(Exception):
    """Raised for missing, foreign, or mismatched brief/snapshot references."""


class ContentBriefOutcomeLearningValidationError(Exception):
    """Raised for invalid creator-authored learning input."""


class ContentBriefOutcomeLearningRepository(Protocol):
    async def create(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
        data: CreateContentBriefOutcomeLearningInput,
    ) -> ContentBriefOutcomeLearning | None: ...

    async def list_for_creator(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
        limit: int,
    ) -> tuple[ContentBriefOutcomeLearning, ...] | None: ...


class ContentBriefOutcomeLearningReadRepository(Protocol):
    async def list_for_creator(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
        limit: int,
    ) -> tuple[ContentBriefOutcomeLearning, ...] | None: ...


class CreatorOutcomeLearningFeedRepository(Protocol):
    async def list_for_creator_feed(
        self,
        creator_id: UUID,
        limit: int,
    ) -> tuple[ContentBriefOutcomeLearning, ...]: ...


class ContentBriefOutcomeLearningUnitOfWork(Protocol):
    @property
    def content_brief_outcome_learnings(
        self,
    ) -> ContentBriefOutcomeLearningRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...


class CreateContentBriefOutcomeLearning:
    def __init__(self, unit_of_work: ContentBriefOutcomeLearningUnitOfWork) -> None:
        self._unit_of_work = unit_of_work

    async def execute(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
        data: CreateContentBriefOutcomeLearningInput,
    ) -> ContentBriefOutcomeLearning:
        if any(
            not value.strip() or len(value) > MAX_OUTCOME_LEARNING_FIELD_LENGTH
            for value in (data.what_worked, data.what_to_change)
        ):
            raise ContentBriefOutcomeLearningValidationError
        async with self._unit_of_work:
            learning = await self._unit_of_work.content_brief_outcome_learnings.create(
                creator_id,
                content_brief_id,
                data,
            )
            if learning is None:
                raise ContentBriefOutcomeLearningNotFoundError
            await self._unit_of_work.commit()
        return learning


class ListContentBriefOutcomeLearnings:
    def __init__(self, repository: ContentBriefOutcomeLearningReadRepository) -> None:
        self._repository = repository

    async def execute(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
        limit: int = 25,
    ) -> tuple[ContentBriefOutcomeLearning, ...]:
        if not 1 <= limit <= MAX_OUTCOME_LEARNINGS_PAGE_SIZE:
            raise ContentBriefOutcomeLearningValidationError
        learnings = await self._repository.list_for_creator(creator_id, content_brief_id, limit)
        if learnings is None:
            raise ContentBriefOutcomeLearningNotFoundError
        return learnings


class ListCreatorOutcomeLearnings:
    def __init__(self, repository: CreatorOutcomeLearningFeedRepository) -> None:
        self._repository = repository

    async def execute(
        self,
        creator_id: UUID,
        limit: int = 25,
    ) -> tuple[ContentBriefOutcomeLearning, ...]:
        if not 1 <= limit <= MAX_OUTCOME_LEARNINGS_PAGE_SIZE:
            raise ContentBriefOutcomeLearningValidationError
        return await self._repository.list_for_creator_feed(creator_id, limit)
