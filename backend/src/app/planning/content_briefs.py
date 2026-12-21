"""Provider-neutral creator planning use cases for draft content briefs."""

from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

MAX_CONTENT_BRIEFS_PAGE_SIZE = 100
DEFAULT_CONTENT_BRIEFS_PAGE_SIZE = 25
MAX_OBJECTIVE_LENGTH = 500
MAX_CONCEPT_LENGTH = 2000
MAX_HOOK_LENGTH = 500
MAX_INTENDED_CONTENT_FORMAT_LENGTH = 128


@dataclass(frozen=True)
class CreateContentBriefInput:
    source_creator_profile_baseline_id: UUID
    objective: str
    concept: str
    hook: str
    intended_content_format: str
    source_outcome_learning_id: UUID | None = None
    source_strategy_proposal_id: UUID | None = None


@dataclass(frozen=True)
class ContentBrief:
    id: UUID
    creator_id: UUID
    source_creator_profile_baseline_id: UUID | None
    status: str
    objective: str
    concept: str
    hook: str
    intended_content_format: str
    published_content_item_id: UUID | None
    created_at: datetime
    source_outcome_learning_id: UUID | None = None
    source_strategy_proposal_id: UUID | None = None
    source_decision_id: UUID | None = None
    version: int = 1


class ContentBriefSourceBaselineNotFoundError(Exception):
    """Raised when the requested immutable source baseline is absent or unowned."""


class ContentBriefLineageMismatchError(Exception):
    """Raised when supplied proposal lineage conflicts with the requested brief lineage."""


class ContentBriefNotFoundError(Exception):
    """Raised when a requested content brief is absent or unowned."""


class ContentBriefPublicationConflictError(Exception):
    """Raised when a brief cannot be published to the requested content item."""


class ContentBriefValidationError(Exception):
    """Raised when concise creator-authored planning input is invalid."""


class ContentBriefRepository(Protocol):
    async def create(
        self, creator_id: UUID, data: CreateContentBriefInput
    ) -> ContentBrief | None: ...

    async def mark_ready(self, creator_id: UUID, content_brief_id: UUID) -> ContentBrief | None: ...

    async def mark_published(
        self, creator_id: UUID, content_brief_id: UUID, content_item_id: UUID
    ) -> ContentBrief | None: ...

    async def list_for_creator(self, creator_id: UUID, limit: int) -> tuple[ContentBrief, ...]: ...


class ContentBriefReadRepository(Protocol):
    async def list_for_creator(self, creator_id: UUID, limit: int) -> tuple[ContentBrief, ...]: ...


class ContentBriefUnitOfWork(Protocol):
    @property
    def content_briefs(self) -> ContentBriefRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...


class CreateContentBrief:
    def __init__(self, unit_of_work: ContentBriefUnitOfWork) -> None:
        self._unit_of_work = unit_of_work

    async def execute(self, creator_id: UUID, data: CreateContentBriefInput) -> ContentBrief:
        _validate_input(data)
        async with self._unit_of_work:
            brief = await self._unit_of_work.content_briefs.create(creator_id, data)
            if brief is None:
                raise ContentBriefSourceBaselineNotFoundError
            await self._unit_of_work.commit()
        return brief


class MarkContentBriefReady:
    def __init__(self, unit_of_work: ContentBriefUnitOfWork) -> None:
        self._unit_of_work = unit_of_work

    async def execute(self, creator_id: UUID, content_brief_id: UUID) -> ContentBrief:
        async with self._unit_of_work:
            brief = await self._unit_of_work.content_briefs.mark_ready(creator_id, content_brief_id)
            if brief is None:
                raise ContentBriefNotFoundError
            await self._unit_of_work.commit()
        return brief


class MarkContentBriefPublished:
    def __init__(self, unit_of_work: ContentBriefUnitOfWork) -> None:
        self._unit_of_work = unit_of_work

    async def execute(
        self, creator_id: UUID, content_brief_id: UUID, content_item_id: UUID
    ) -> ContentBrief:
        async with self._unit_of_work:
            brief = await self._unit_of_work.content_briefs.mark_published(
                creator_id, content_brief_id, content_item_id
            )
            if brief is None:
                raise ContentBriefNotFoundError
            await self._unit_of_work.commit()
        return brief


class ListContentBriefs:
    def __init__(self, repository: ContentBriefReadRepository) -> None:
        self._repository = repository

    async def execute(
        self, creator_id: UUID, limit: int = DEFAULT_CONTENT_BRIEFS_PAGE_SIZE
    ) -> tuple[ContentBrief, ...]:
        if not 1 <= limit <= MAX_CONTENT_BRIEFS_PAGE_SIZE:
            raise ContentBriefValidationError("invalid_limit")
        return await self._repository.list_for_creator(creator_id, limit)


def _validate_input(data: CreateContentBriefInput) -> None:
    fields = (
        (data.objective, MAX_OBJECTIVE_LENGTH),
        (data.concept, MAX_CONCEPT_LENGTH),
        (data.hook, MAX_HOOK_LENGTH),
        (data.intended_content_format, MAX_INTENDED_CONTENT_FORMAT_LENGTH),
    )
    if any(not value.strip() or len(value) > maximum for value, maximum in fields):
        raise ContentBriefValidationError("blank_field")
