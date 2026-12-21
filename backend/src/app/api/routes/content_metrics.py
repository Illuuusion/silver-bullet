from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from app.api.dependencies import get_development_creator_id, get_sync_content_metrics
from app.social.application.errors import (
    ContentSyncError,
    OAuthProviderError,
    PersistenceConflictError,
)
from app.social.application.metrics import SyncContentMetrics
from app.social.application.metrics_dtos import SyncContentMetricsInput

router = APIRouter(prefix="/api/v1/content", tags=["content-metrics"])


class SyncContentMetricsResponse(BaseModel):
    content_item_id: UUID
    observed_at: str
    metrics_persisted: int
    metric_names: list[str]


@router.post("/{content_item_id}/metrics/sync", response_model=SyncContentMetricsResponse)
async def sync_content_metrics(
    content_item_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[SyncContentMetrics, Depends(get_sync_content_metrics)],
) -> SyncContentMetricsResponse:
    try:
        result = await service.execute(
            SyncContentMetricsInput(creator_id=creator_id, content_item_id=content_item_id)
        )
    except (ContentSyncError, OAuthProviderError, PersistenceConflictError) as error:
        raise _metrics_error(error) from error
    return SyncContentMetricsResponse(
        content_item_id=result.content_item_id,
        observed_at=result.observed_at.isoformat(),
        metrics_persisted=len(result.metrics),
        metric_names=[item.metric_name for item in result.metrics],
    )


def _metrics_error(error: Exception) -> HTTPException:
    if isinstance(error, ContentSyncError):
        if error.kind in {"content_item_not_found", "content_item_not_owned"}:
            return HTTPException(status_code=404, detail="Content item not found")
        return HTTPException(status_code=409, detail="Content metrics could not be synchronized")
    if isinstance(error, OAuthProviderError):
        code = {
            "invalid_token": 401,
            "permission_denied": 403,
            "provider_unavailable": 503,
            "authentication_or_permission_failure": 403,
            "rate_limited": 429,
            "timeout": 503,
            "network_failure": 503,
        }.get(error.kind, 502)
        return HTTPException(status_code=code, detail="Instagram insights request failed")
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT, detail="Content metrics could not be persisted"
    )
