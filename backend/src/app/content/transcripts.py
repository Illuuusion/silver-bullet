import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

MAX_TRANSCRIPT_LIST_SIZE = 100


@dataclass(frozen=True)
class ContentTranscript:
    id: UUID
    media_asset_id: UUID
    language: str | None
    text: str
    sha256: str
    created_at: datetime
    origin: str = "manual"
    stt_version: int | None = None
    model_id: str | None = None
    config_version: str | None = None


@dataclass(frozen=True, kw_only=True)
class TranscriptSegmentV1:
    ordinal: int
    start_seconds: Decimal
    end_seconds: Decimal
    text: str


@dataclass(frozen=True, kw_only=True)
class GeneratedTranscriptInput:
    input_duration_seconds: Decimal | None = None
    source_revision: int | None = None
    media_source_sha256: str | None = None
    asset_id: UUID
    stt_version: int
    model_id: str
    config_version: str
    language: str | None
    text: str
    segments: tuple[TranscriptSegmentV1, ...]


@dataclass(frozen=True, kw_only=True)
class GeneratedTranscriptArtifactV1:
    schema_version: int
    transcript: ContentTranscript
    segments: tuple[TranscriptSegmentV1, ...]


@dataclass(frozen=True)
class RegisterContentTranscriptInput:
    creator_id: UUID
    content_item_id: UUID
    media_asset_id: UUID
    language: str
    text: str
    sha256: str


class ContentTranscriptNotFoundError(Exception):
    pass


class ContentTranscriptValidationError(Exception):
    pass


class GeneratedTranscriptConflictError(Exception):
    pass


@dataclass(frozen=True)
class ContentTranscriptEvidence:
    transcript_id: UUID
    media_asset_id: UUID
    language: str | None
    sha256: str
    character_count: int
    non_whitespace_character_count: int
    line_count: int
    whitespace_delimited_token_count: int


class ContentTranscriptRepository(Protocol):
    async def register(self, data: RegisterContentTranscriptInput) -> ContentTranscript | None: ...


class GeneratedTranscriptRepository(Protocol):
    async def register_generated(
        self, data: GeneratedTranscriptInput, content_sha256: str
    ) -> GeneratedTranscriptArtifactV1 | None: ...


class ContentTranscriptReadRepository(Protocol):
    async def list_for_creator(
        self, creator_id: UUID, content_item_id: UUID, media_asset_id: UUID, limit: int
    ) -> tuple[ContentTranscript, ...] | None: ...


class ContentTranscriptEvidenceReadRepository(Protocol):
    async def get_for_creator(
        self, creator_id: UUID, content_item_id: UUID, media_asset_id: UUID, transcript_id: UUID
    ) -> ContentTranscript | None: ...

    async def list_for_content(
        self, creator_id: UUID, content_item_id: UUID, limit: int
    ) -> tuple[ContentTranscript, ...] | None: ...


class ContentTranscriptUnitOfWork(Protocol):
    @property
    def transcripts(self) -> ContentTranscriptRepository: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...
    async def commit(self) -> None: ...


class GeneratedTranscriptUnitOfWork(Protocol):
    @property
    def transcripts(self) -> GeneratedTranscriptRepository: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...
    async def commit(self) -> None: ...


class RegisterContentTranscript:
    def __init__(self, uow: ContentTranscriptUnitOfWork) -> None:
        self._uow = uow

    async def execute(self, data: RegisterContentTranscriptInput) -> ContentTranscript:
        if (
            not data.language.strip()
            or not data.text.strip()
            or len(data.language) > 32
            or len(data.text) > 100000
            or not re.fullmatch(r"[0-9a-fA-F]{64}", data.sha256)
        ):
            raise ContentTranscriptValidationError
        async with self._uow:
            transcript = await self._uow.transcripts.register(data)
            if transcript is None:
                raise ContentTranscriptNotFoundError
            await self._uow.commit()
        return transcript


class RegisterGeneratedTranscript:
    def __init__(self, uow: GeneratedTranscriptUnitOfWork) -> None:
        self._uow = uow

    async def execute(self, data: GeneratedTranscriptInput) -> GeneratedTranscriptArtifactV1:
        duration = data.input_duration_seconds
        if duration is not None and (not duration.is_finite() or duration <= 0):
            raise ContentTranscriptValidationError
        if (
            data.stt_version < 1
            or not data.model_id.strip()
            or not 1 <= len(data.model_id) <= 255
            or not data.config_version.strip()
            or not 1 <= len(data.config_version) <= 64
            or (data.language is not None and not 1 <= len(data.language) <= 32)
            or (bool(data.text.strip()) and data.language is None)
            or (not data.text.strip() and data.text != "")
            or len(data.text) > 100000
        ):
            raise ContentTranscriptValidationError
        previous_end = Decimal(0)
        for ordinal, segment in enumerate(data.segments):
            if (
                segment.ordinal != ordinal
                or not segment.start_seconds.is_finite()
                or not segment.end_seconds.is_finite()
                or segment.start_seconds < previous_end
                or segment.end_seconds < segment.start_seconds
                or (
                    duration is not None
                    and not segment.start_seconds < segment.end_seconds <= duration
                )
                or segment.end_seconds >= Decimal("10000000")
                or segment.start_seconds != segment.start_seconds.quantize(Decimal("0.001"))
                or segment.end_seconds != segment.end_seconds.quantize(Decimal("0.001"))
                or not segment.text.strip()
            ):
                raise ContentTranscriptValidationError
            previous_end = segment.end_seconds
        if bool(data.text.strip()) != bool(data.segments):
            raise ContentTranscriptValidationError
        content_sha256 = sha256(data.text.encode("utf-8")).hexdigest()
        async with self._uow:
            transcript = await self._uow.transcripts.register_generated(data, content_sha256)
            if transcript is None:
                raise ContentTranscriptNotFoundError
            await self._uow.commit()
        return transcript


class ListContentTranscripts:
    def __init__(self, repository: ContentTranscriptReadRepository) -> None:
        self._repository = repository

    async def execute(
        self, creator_id: UUID, content_item_id: UUID, media_asset_id: UUID, limit: int = 25
    ) -> tuple[ContentTranscript, ...]:
        if not 1 <= limit <= MAX_TRANSCRIPT_LIST_SIZE:
            raise ContentTranscriptValidationError
        transcripts = await self._repository.list_for_creator(
            creator_id, content_item_id, media_asset_id, limit
        )
        if transcripts is None:
            raise ContentTranscriptNotFoundError
        return transcripts


class GetContentTranscriptEvidence:
    def __init__(self, repository: ContentTranscriptEvidenceReadRepository) -> None:
        self._repository = repository

    async def execute(
        self, creator_id: UUID, content_item_id: UUID, media_asset_id: UUID, transcript_id: UUID
    ) -> ContentTranscriptEvidence:
        transcript = await self._repository.get_for_creator(
            creator_id, content_item_id, media_asset_id, transcript_id
        )
        if transcript is None:
            raise ContentTranscriptNotFoundError
        return transcript_evidence(transcript)


class ListContentTranscriptEvidence:
    def __init__(self, repository: ContentTranscriptEvidenceReadRepository) -> None:
        self._repository = repository

    async def execute(
        self, creator_id: UUID, content_item_id: UUID, limit: int = 25
    ) -> tuple[ContentTranscriptEvidence, ...]:
        if not 1 <= limit <= MAX_TRANSCRIPT_LIST_SIZE:
            raise ContentTranscriptValidationError
        transcripts = await self._repository.list_for_content(creator_id, content_item_id, limit)
        if transcripts is None:
            raise ContentTranscriptNotFoundError
        return tuple(transcript_evidence(transcript) for transcript in transcripts)


def transcript_evidence(transcript: ContentTranscript) -> ContentTranscriptEvidence:
    text = transcript.text
    return ContentTranscriptEvidence(
        transcript.id,
        transcript.media_asset_id,
        transcript.language,
        transcript.sha256,
        len(text),
        sum(not character.isspace() for character in text),
        max(1, len(text.splitlines())) if text else 0,
        len(text.split()),
    )
