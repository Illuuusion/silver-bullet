from datetime import UTC, datetime
from types import TracebackType
from uuid import UUID

import pytest

from app.content.transcripts import (
    ContentTranscript,
    ContentTranscriptNotFoundError,
    ContentTranscriptValidationError,
    ListContentTranscripts,
    RegisterContentTranscript,
    RegisterContentTranscriptInput,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
ASSET_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
NOW = datetime(2026, 9, 10, tzinfo=UTC)


class Repo:
    def __init__(self, result: ContentTranscript | None) -> None:
        self.result = result
        self.register_calls: list[RegisterContentTranscriptInput] = []
        self.list_calls: list[tuple[UUID, UUID, UUID, int]] = []

    async def register(self, data: RegisterContentTranscriptInput) -> ContentTranscript | None:
        self.register_calls.append(data)
        return self.result

    async def list_for_creator(
        self, creator_id: UUID, content_item_id: UUID, media_asset_id: UUID, limit: int
    ) -> tuple[ContentTranscript, ...] | None:
        self.list_calls.append((creator_id, content_item_id, media_asset_id, limit))
        return ()


class Uow:
    def __init__(self, result: ContentTranscript | None) -> None:
        self.transcripts = Repo(result)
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


def data(text: str = "hello") -> RegisterContentTranscriptInput:
    return RegisterContentTranscriptInput(CREATOR_ID, CONTENT_ID, ASSET_ID, "en", text, "a" * 64)


def transcript() -> ContentTranscript:
    return ContentTranscript(UUID(int=1), ASSET_ID, "en", "hello", "a" * 64, NOW)


@pytest.mark.asyncio
async def test_register_delegates_exactly_and_commits() -> None:
    uow = Uow(transcript())
    assert await RegisterContentTranscript(uow).execute(data()) == transcript()
    assert uow.committed and uow.transcripts.register_calls == [data()]


@pytest.mark.asyncio
async def test_validation_precedes_uow_and_not_found_maps() -> None:
    uow = Uow(transcript())
    with pytest.raises(ContentTranscriptValidationError):
        await RegisterContentTranscript(uow).execute(data(" "))
    assert not uow.entered
    with pytest.raises(ContentTranscriptNotFoundError):
        await RegisterContentTranscript(Uow(None)).execute(data())


@pytest.mark.asyncio
async def test_list_empty_and_bounds_delegate() -> None:
    repo = Repo(None)
    assert await ListContentTranscripts(repo).execute(CREATOR_ID, CONTENT_ID, ASSET_ID) == ()
    assert repo.list_calls == [(CREATOR_ID, CONTENT_ID, ASSET_ID, 25)]
    with pytest.raises(ContentTranscriptValidationError):
        await ListContentTranscripts(repo).execute(CREATOR_ID, CONTENT_ID, ASSET_ID, 0)
