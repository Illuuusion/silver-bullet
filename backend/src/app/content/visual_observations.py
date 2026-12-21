"""Provider-neutral immutable creator-authored visual observations."""

import re
from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

MAX_VISUAL_OBSERVATION_LIST_SIZE = 100
MAX_OBSERVATION_KIND_LENGTH = 64
MAX_OBSERVATION_LENGTH = 1000


@dataclass(frozen=True)
class ContentVisualObservation:
    id: UUID
    media_asset_id: UUID
    observed_at_ms: int
    observation_kind: str
    observation: str
    sha256: str
    created_at: datetime


@dataclass(frozen=True)
class RegisterContentVisualObservationInput:
    creator_id: UUID
    content_item_id: UUID
    media_asset_id: UUID
    observed_at_ms: int
    observation_kind: str
    observation: str
    sha256: str


class ContentVisualObservationNotFoundError(Exception):
    """Raised when the owned canonical content/media graph is unavailable."""


class ContentVisualObservationValidationError(Exception):
    """Raised when creator-authored observation input is invalid."""


class ContentVisualObservationRepository(Protocol):
    async def register(
        self, data: RegisterContentVisualObservationInput
    ) -> ContentVisualObservation | None: ...


class ContentVisualObservationReadRepository(Protocol):
    async def list_for_creator(
        self,
        creator_id: UUID,
        content_item_id: UUID,
        media_asset_id: UUID,
        limit: int,
    ) -> tuple[ContentVisualObservation, ...] | None: ...


class ContentVisualObservationUnitOfWork(Protocol):
    @property
    def visual_observations(self) -> ContentVisualObservationRepository: ...

    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...
    async def commit(self) -> None: ...


class RegisterContentVisualObservation:
    def __init__(self, uow: ContentVisualObservationUnitOfWork) -> None:
        self._uow = uow

    async def execute(
        self, data: RegisterContentVisualObservationInput
    ) -> ContentVisualObservation:
        if not _valid(data):
            raise ContentVisualObservationValidationError
        async with self._uow:
            observation = await self._uow.visual_observations.register(data)
            if observation is None:
                raise ContentVisualObservationNotFoundError
            await self._uow.commit()
        return observation


class ListContentVisualObservations:
    def __init__(self, repository: ContentVisualObservationReadRepository) -> None:
        self._repository = repository

    async def execute(
        self,
        creator_id: UUID,
        content_item_id: UUID,
        media_asset_id: UUID,
        limit: int = 25,
    ) -> tuple[ContentVisualObservation, ...]:
        if not 1 <= limit <= MAX_VISUAL_OBSERVATION_LIST_SIZE:
            raise ContentVisualObservationValidationError
        observations = await self._repository.list_for_creator(
            creator_id,
            content_item_id,
            media_asset_id,
            limit,
        )
        if observations is None:
            raise ContentVisualObservationNotFoundError
        return observations


def _valid(data: RegisterContentVisualObservationInput) -> bool:
    return (
        data.observed_at_ms >= 0
        and bool(data.observation_kind.strip())
        and len(data.observation_kind) <= MAX_OBSERVATION_KIND_LENGTH
        and bool(data.observation.strip())
        and len(data.observation) <= MAX_OBSERVATION_LENGTH
        and re.fullmatch(r"[0-9a-fA-F]{64}", data.sha256) is not None
    )
