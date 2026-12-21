from datetime import UTC, datetime
from types import TracebackType
from uuid import UUID

import pytest

from app.content.visual_observations import (
    ContentVisualObservation,
    ContentVisualObservationNotFoundError,
    ContentVisualObservationValidationError,
    ListContentVisualObservations,
    RegisterContentVisualObservation,
    RegisterContentVisualObservationInput,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
ASSET_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
NOW = datetime(2026, 9, 11, tzinfo=UTC)


def data() -> RegisterContentVisualObservationInput:
    return RegisterContentVisualObservationInput(
        CREATOR_ID, CONTENT_ID, ASSET_ID, 0, "scene", "Creator-authored scene fact", "a" * 64
    )


def observation() -> ContentVisualObservation:
    return ContentVisualObservation(
        UUID(int=1),
        ASSET_ID,
        0,
        "scene",
        "Creator-authored scene fact",
        "a" * 64,
        NOW,
    )


class Repo:
    def __init__(
        self,
        result: ContentVisualObservation | None,
        listed: tuple[ContentVisualObservation, ...] | None = (),
    ) -> None:
        self.result = result
        self.listed = listed
        self.calls: list[RegisterContentVisualObservationInput] = []
        self.list_calls: list[tuple[UUID, UUID, UUID, int]] = []

    async def register(
        self, data: RegisterContentVisualObservationInput
    ) -> ContentVisualObservation | None:
        self.calls.append(data)
        return self.result

    async def list_for_creator(
        self,
        creator_id: UUID,
        content_item_id: UUID,
        media_asset_id: UUID,
        limit: int,
    ) -> tuple[ContentVisualObservation, ...] | None:
        self.list_calls.append((creator_id, content_item_id, media_asset_id, limit))
        return self.listed


class Uow:
    def __init__(self, result: ContentVisualObservation | None) -> None:
        self.visual_observations = Repo(result)
        self.entered = False
        self.committed = False

    async def __aenter__(self) -> "Uow":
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
async def test_register_delegates_idempotent_result_and_commits() -> None:
    uow = Uow(observation())
    assert await RegisterContentVisualObservation(uow).execute(data()) == observation()
    assert uow.committed and uow.visual_observations.calls == [data()]


@pytest.mark.asyncio
async def test_validation_precedes_uow_not_found_and_list_bounds() -> None:
    invalid_inputs = (
        RegisterContentVisualObservationInput(
            CREATOR_ID, CONTENT_ID, ASSET_ID, -1, "scene", "fact", "a" * 64
        ),
        RegisterContentVisualObservationInput(
            CREATOR_ID, CONTENT_ID, ASSET_ID, 0, " ", "fact", "a" * 64
        ),
        RegisterContentVisualObservationInput(
            CREATOR_ID, CONTENT_ID, ASSET_ID, 0, "x" * 65, "fact", "a" * 64
        ),
        RegisterContentVisualObservationInput(
            CREATOR_ID, CONTENT_ID, ASSET_ID, 0, "scene", " ", "a" * 64
        ),
        RegisterContentVisualObservationInput(
            CREATOR_ID, CONTENT_ID, ASSET_ID, 0, "scene", "x" * 1001, "a" * 64
        ),
        RegisterContentVisualObservationInput(
            CREATOR_ID, CONTENT_ID, ASSET_ID, 0, "scene", "fact", "bad"
        ),
    )
    for invalid in invalid_inputs:
        uow = Uow(observation())
        with pytest.raises(ContentVisualObservationValidationError):
            await RegisterContentVisualObservation(uow).execute(invalid)
        assert not uow.entered
    with pytest.raises(ContentVisualObservationNotFoundError):
        await RegisterContentVisualObservation(Uow(None)).execute(data())
    first = observation()
    second = ContentVisualObservation(UUID(int=2), ASSET_ID, 1, "cut", "Second", "b" * 64, NOW)
    repo = Repo(None, (first, second))
    assert await ListContentVisualObservations(repo).execute(CREATOR_ID, CONTENT_ID, ASSET_ID) == (
        first,
        second,
    )
    assert repo.list_calls == [(CREATOR_ID, CONTENT_ID, ASSET_ID, 25)]
    for limit in (0, 101):
        with pytest.raises(ContentVisualObservationValidationError):
            await ListContentVisualObservations(repo).execute(
                CREATOR_ID, CONTENT_ID, ASSET_ID, limit
            )
    with pytest.raises(ContentVisualObservationNotFoundError):
        await ListContentVisualObservations(Repo(None, None)).execute(
            CREATOR_ID, CONTENT_ID, ASSET_ID
        )
