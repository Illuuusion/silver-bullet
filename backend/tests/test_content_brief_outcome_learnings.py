from datetime import UTC, datetime
from types import TracebackType
from uuid import UUID

import pytest

from app.planning.content_brief_outcome_learnings import (
    MAX_OUTCOME_LEARNING_FIELD_LENGTH,
    ContentBriefOutcomeLearning,
    ContentBriefOutcomeLearningNotFoundError,
    ContentBriefOutcomeLearningValidationError,
    CreateContentBriefOutcomeLearning,
    CreateContentBriefOutcomeLearningInput,
    ListContentBriefOutcomeLearnings,
    ListCreatorOutcomeLearnings,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
BRIEF_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
SNAPSHOT_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
NOW = datetime(2026, 9, 9, tzinfo=UTC)


class FakeRepository:
    def __init__(self) -> None:
        self.created: list[CreateContentBriefOutcomeLearningInput] = []
        self.create_result: ContentBriefOutcomeLearning | None = learning()
        self.list_result: tuple[ContentBriefOutcomeLearning, ...] | None = ()
        self.feed_result: tuple[ContentBriefOutcomeLearning, ...] = ()
        self.feed_calls: list[tuple[UUID, int]] = []

    async def create(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
        data: CreateContentBriefOutcomeLearningInput,
    ) -> ContentBriefOutcomeLearning | None:
        self.created.append(data)
        return self.create_result

    async def list_for_creator(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
        limit: int,
    ) -> tuple[ContentBriefOutcomeLearning, ...] | None:
        return self.list_result

    async def list_for_creator_feed(
        self,
        creator_id: UUID,
        limit: int,
    ) -> tuple[ContentBriefOutcomeLearning, ...]:
        self.feed_calls.append((creator_id, limit))
        return self.feed_result


class FakeUow:
    def __init__(self, repository: FakeRepository) -> None:
        self.content_brief_outcome_learnings = repository
        self.committed = False
        self.entered = False

    async def __aenter__(self) -> "FakeUow":
        self.entered = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True


@pytest.mark.asyncio
async def test_create_validates_and_commits_an_owned_learning() -> None:
    repository = FakeRepository()
    uow = FakeUow(repository)
    result = await CreateContentBriefOutcomeLearning(uow).execute(CREATOR_ID, BRIEF_ID, data())

    assert result == learning()
    assert repository.created == [data()]
    assert uow.committed is True


@pytest.mark.asyncio
async def test_create_rejects_invalid_or_missing_owned_references() -> None:
    repository = FakeRepository()
    uow = FakeUow(repository)
    service = CreateContentBriefOutcomeLearning(uow)

    with pytest.raises(ContentBriefOutcomeLearningValidationError):
        await service.execute(CREATOR_ID, BRIEF_ID, data(what_worked=" "))
    with pytest.raises(ContentBriefOutcomeLearningValidationError):
        await service.execute(
            CREATOR_ID,
            BRIEF_ID,
            data(what_to_change="x" * (MAX_OUTCOME_LEARNING_FIELD_LENGTH + 1)),
        )
    assert uow.entered is False

    repository.create_result = None
    with pytest.raises(ContentBriefOutcomeLearningNotFoundError):
        await service.execute(CREATOR_ID, BRIEF_ID, data())
    assert uow.committed is False


@pytest.mark.asyncio
async def test_list_preserves_owned_empty_results_and_maps_missing_to_not_found() -> None:
    repository = FakeRepository()
    service = ListContentBriefOutcomeLearnings(repository)

    assert await service.execute(CREATOR_ID, BRIEF_ID) == ()
    repository.list_result = None
    with pytest.raises(ContentBriefOutcomeLearningNotFoundError):
        await service.execute(CREATOR_ID, BRIEF_ID)
    with pytest.raises(ContentBriefOutcomeLearningValidationError):
        await service.execute(CREATOR_ID, BRIEF_ID, 0)
    with pytest.raises(ContentBriefOutcomeLearningValidationError):
        await service.execute(CREATOR_ID, BRIEF_ID, 101)


@pytest.mark.asyncio
async def test_creator_feed_delegates_and_validates_bounds() -> None:
    repository = FakeRepository()
    service = ListCreatorOutcomeLearnings(repository)

    assert await service.execute(CREATOR_ID) == ()
    repository.feed_result = (learning(),)
    assert await service.execute(CREATOR_ID, 1) == (learning(),)
    assert repository.feed_calls == [(CREATOR_ID, 25), (CREATOR_ID, 1)]
    with pytest.raises(ContentBriefOutcomeLearningValidationError):
        await service.execute(CREATOR_ID, 0)
    with pytest.raises(ContentBriefOutcomeLearningValidationError):
        await service.execute(CREATOR_ID, 101)


def data(
    *,
    what_worked: str = "A concise hook held attention.",
    what_to_change: str = "Open with the outcome sooner.",
) -> CreateContentBriefOutcomeLearningInput:
    return CreateContentBriefOutcomeLearningInput(
        outcome_snapshot_id=SNAPSHOT_ID,
        what_worked=what_worked,
        what_to_change=what_to_change,
    )


def learning() -> ContentBriefOutcomeLearning:
    return ContentBriefOutcomeLearning(
        id=UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727"),
        creator_id=CREATOR_ID,
        content_brief_id=BRIEF_ID,
        outcome_snapshot_id=SNAPSHOT_ID,
        what_worked="A concise hook held attention.",
        what_to_change="Open with the outcome sooner.",
        created_at=NOW,
    )
