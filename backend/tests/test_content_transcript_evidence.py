from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.content.transcripts import (
    ContentTranscript,
    ContentTranscriptNotFoundError,
    ContentTranscriptValidationError,
    GetContentTranscriptEvidence,
    ListContentTranscriptEvidence,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
ASSET_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
TRANSCRIPT_ID = UUID("d1172f8e-2cbf-47a2-a327-03c1b1114ff7")
NOW = datetime(2026, 9, 10, tzinfo=UTC)


def transcript(
    transcript_id: UUID = TRANSCRIPT_ID,
    language: str = "ru",
    text: str = "Hi\nмир  \t!",
    sha256: str = "a" * 64,
) -> ContentTranscript:
    return ContentTranscript(transcript_id, ASSET_ID, language, text, sha256, NOW)


class Repository:
    def __init__(self, transcript: ContentTranscript | None) -> None:
        self.transcript = transcript
        self.calls: list[tuple[UUID, UUID, UUID, UUID]] = []
        self.list_result: tuple[ContentTranscript, ...] | None = ()
        self.list_calls: list[tuple[UUID, UUID, int]] = []

    async def get_for_creator(
        self, creator_id: UUID, content_item_id: UUID, media_asset_id: UUID, transcript_id: UUID
    ) -> ContentTranscript | None:
        self.calls.append((creator_id, content_item_id, media_asset_id, transcript_id))
        return self.transcript

    async def list_for_content(
        self, creator_id: UUID, content_item_id: UUID, limit: int
    ) -> tuple[ContentTranscript, ...] | None:
        self.list_calls.append((creator_id, content_item_id, limit))
        return self.list_result


@pytest.mark.asyncio
async def test_evidence_calculates_exact_multiline_non_ascii_facts() -> None:
    repository = Repository(transcript())
    evidence = await GetContentTranscriptEvidence(repository).execute(
        CREATOR_ID, CONTENT_ID, ASSET_ID, TRANSCRIPT_ID
    )
    assert (
        evidence.transcript_id,
        evidence.media_asset_id,
        evidence.language,
        evidence.sha256,
    ) == (TRANSCRIPT_ID, ASSET_ID, "ru", "a" * 64)
    assert (
        evidence.character_count,
        evidence.non_whitespace_character_count,
        evidence.line_count,
        evidence.whitespace_delimited_token_count,
    ) == (10, 6, 2, 3)
    assert repository.calls == [(CREATOR_ID, CONTENT_ID, ASSET_ID, TRANSCRIPT_ID)]


@pytest.mark.asyncio
async def test_evidence_maps_missing_owned_graph_to_not_found() -> None:
    with pytest.raises(ContentTranscriptNotFoundError):
        await GetContentTranscriptEvidence(Repository(None)).execute(
            CREATOR_ID, CONTENT_ID, ASSET_ID, TRANSCRIPT_ID
        )


@pytest.mark.asyncio
async def test_content_evidence_feed_maps_delegates_empty_not_found_and_bounds() -> None:
    repository = Repository(transcript())
    second = transcript(UUID(int=9), "en", "two", "b" * 64)
    repository.list_result = (transcript(), second)
    result = await ListContentTranscriptEvidence(repository).execute(CREATOR_ID, CONTENT_ID, 10)
    assert [
        (item.transcript_id, item.character_count, item.whitespace_delimited_token_count)
        for item in result
    ] == [(TRANSCRIPT_ID, 10, 3), (UUID(int=9), 3, 1)]
    assert repository.list_calls == [(CREATOR_ID, CONTENT_ID, 10)]
    repository.list_result = ()
    assert await ListContentTranscriptEvidence(repository).execute(CREATOR_ID, CONTENT_ID) == ()
    repository.list_result = None
    with pytest.raises(ContentTranscriptNotFoundError):
        await ListContentTranscriptEvidence(repository).execute(CREATOR_ID, CONTENT_ID)
    for limit in (0, 101):
        with pytest.raises(ContentTranscriptValidationError):
            await ListContentTranscriptEvidence(repository).execute(CREATOR_ID, CONTENT_ID, limit)
