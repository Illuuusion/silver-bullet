"""Creator-scoped transport for immutable visual observations."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.api.dependencies import (
    get_development_creator_id,
    get_list_content_visual_observations,
    get_register_content_visual_observation,
)
from app.content.visual_observations import (
    ContentVisualObservationNotFoundError,
    ContentVisualObservationValidationError,
    ListContentVisualObservations,
    RegisterContentVisualObservation,
    RegisterContentVisualObservationInput,
)

router = APIRouter(prefix="/api/v1/content", tags=["content-visual-observations"])


class VisualObservationRequest(BaseModel):
    observed_at_ms: int = Field(ge=0)
    observation_kind: str = Field(min_length=1, max_length=64, pattern=r".*\S.*")
    observation: str = Field(min_length=1, max_length=1000, pattern=r".*\S.*")
    sha256: str = Field(pattern="^[0-9a-fA-F]{64}$")


class VisualObservationResponse(BaseModel):
    id: UUID
    media_asset_id: UUID
    observed_at_ms: int
    observation_kind: str
    observation: str
    sha256: str
    created_at: datetime


@router.post(
    "/{content_item_id}/media-assets/{media_asset_id}/visual-observations",
    response_model=VisualObservationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register_visual_observation(
    content_item_id: UUID,
    media_asset_id: UUID,
    request: VisualObservationRequest,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        RegisterContentVisualObservation,
        Depends(get_register_content_visual_observation),
    ],
) -> VisualObservationResponse:
    try:
        item = await service.execute(
            RegisterContentVisualObservationInput(
                creator_id=creator_id,
                content_item_id=content_item_id,
                media_asset_id=media_asset_id,
                observed_at_ms=request.observed_at_ms,
                observation_kind=request.observation_kind,
                observation=request.observation,
                sha256=request.sha256,
            )
        )
        return VisualObservationResponse(**item.__dict__)
    except ContentVisualObservationNotFoundError as error:
        raise HTTPException(status_code=404, detail="Media asset not found") from error
    except ContentVisualObservationValidationError as error:
        raise HTTPException(status_code=422, detail="Invalid visual observation") from error


@router.get(
    "/{content_item_id}/media-assets/{media_asset_id}/visual-observations",
    response_model=list[VisualObservationResponse],
)
async def list_visual_observations(
    content_item_id: UUID,
    media_asset_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        ListContentVisualObservations,
        Depends(get_list_content_visual_observations),
    ],
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> list[VisualObservationResponse]:
    try:
        return [
            VisualObservationResponse(**item.__dict__)
            for item in await service.execute(
                creator_id,
                content_item_id,
                media_asset_id,
                limit,
            )
        ]
    except ContentVisualObservationNotFoundError as error:
        raise HTTPException(status_code=404, detail="Media asset not found") from error
