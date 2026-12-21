from datetime import datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from app.api.dependencies import get_canonical_read_service, get_development_creator_id
from app.social.application.read import CanonicalReadService

router = APIRouter(tags=["canonical-reads"])


class AccountResponse(BaseModel):
    id: UUID
    provider: str
    provider_account_id: str
    username: str | None
    display_name: str | None
    account_type: str | None
    created_at: datetime
    updated_at: datetime


class ContentResponse(BaseModel):
    id: UUID
    provider_content_id: str
    kind: str
    caption: str | None
    permalink: str | None
    published_at: datetime | None
    duration_seconds: Decimal | None
    created_at: datetime
    updated_at: datetime


class MetricResponse(BaseModel):
    metric_name: str
    metric_value: Decimal
    observed_at: datetime


@router.get("/api/v1/social-accounts", response_model=list[AccountResponse])
async def list_accounts(
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[CanonicalReadService, Depends(get_canonical_read_service)],
) -> list[AccountResponse]:
    return [
        AccountResponse(
            id=x.id,
            provider=x.provider,
            provider_account_id=x.provider_account_id,
            username=x.handle,
            display_name=x.display_name,
            account_type=x.account_type,
            created_at=x.created_at,
            updated_at=x.updated_at,
        )
        for x in await service.list_social_accounts(creator_id)
    ]


@router.get("/api/v1/social-accounts/{account_id}/content", response_model=list[ContentResponse])
async def list_content(
    account_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[CanonicalReadService, Depends(get_canonical_read_service)],
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ContentResponse]:
    return [
        ContentResponse(**x.__dict__)
        for x in await service.list_content(creator_id, account_id, limit, offset)
    ]


@router.get("/api/v1/content/{content_id}/metrics", response_model=list[MetricResponse])
async def list_metrics(
    content_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[CanonicalReadService, Depends(get_canonical_read_service)],
    metric_name: str | None = None,
) -> list[MetricResponse]:
    return [
        MetricResponse(**x.__dict__)
        for x in await service.list_metrics(creator_id, content_id, metric_name)
    ]
