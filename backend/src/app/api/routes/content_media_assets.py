from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.api.dependencies import (
    get_development_creator_id,
    get_list_content_media_assets,
    get_register_content_media_asset,
)
from app.content.media_assets import (
    ContentMediaAssetNotFoundError,
    ListContentMediaAssets,
    RegisterContentMediaAsset,
    RegisterContentMediaAssetInput,
)

router = APIRouter(prefix="/api/v1/content", tags=["content-media-assets"])


class ContentMediaAssetResponse(BaseModel):
    id: UUID
    content_item_id: UUID
    storage_key: str
    media_kind: str
    content_type: str
    byte_size: int
    sha256: str
    created_at: datetime


class RegisterContentMediaAssetRequest(BaseModel):
    storage_key: str = Field(min_length=1, max_length=1024)
    media_kind: str = Field(pattern="^(video|image)$")
    content_type: str = Field(min_length=1, max_length=255)
    byte_size: int = Field(gt=0)
    sha256: str = Field(pattern="^[0-9a-fA-F]{64}$")


@router.post(
    "/{content_item_id}/media-assets",
    response_model=ContentMediaAssetResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register_content_media_asset(
    content_item_id: UUID,
    request: RegisterContentMediaAssetRequest,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        RegisterContentMediaAsset,
        Depends(get_register_content_media_asset),
    ],
) -> ContentMediaAssetResponse:
    try:
        asset = await service.execute(
            RegisterContentMediaAssetInput(
                creator_id,
                content_item_id,
                request.storage_key,
                request.media_kind,
                request.content_type,
                request.byte_size,
                request.sha256,
            )
        )
        return ContentMediaAssetResponse(**asset.__dict__)
    except ContentMediaAssetNotFoundError as error:
        raise HTTPException(status_code=404, detail="Content item not found") from error


@router.get("/{content_item_id}/media-assets", response_model=list[ContentMediaAssetResponse])
async def list_content_media_assets(
    content_item_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[ListContentMediaAssets, Depends(get_list_content_media_assets)],
) -> list[ContentMediaAssetResponse]:
    try:
        return [
            ContentMediaAssetResponse(**asset.__dict__)
            for asset in await service.execute(creator_id, content_item_id)
        ]
    except ContentMediaAssetNotFoundError as error:
        raise HTTPException(status_code=404, detail="Content item not found") from error
