"""Development-facing, thin content page synchronization endpoint."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel

from app.api.dependencies import (
    get_development_creator_id,
    get_list_and_persist_social_account_content_page,
    get_request_content_metrics_sync,
    get_request_content_page_sync,
    get_request_incremental_content_sync,
    get_request_initial_content_sync,
)
from app.social.application.content_listing import ListAndPersistSocialAccountContentPage
from app.social.application.content_listing_dtos import ListAndPersistSocialAccountContentPageInput
from app.social.application.content_metrics_sync_requests import (
    ContentMetricsSyncRequestResult,
    RequestContentMetricsSync,
    RequestContentMetricsSyncInput,
)
from app.social.application.content_sync_requests import (
    ContentPageSyncRequestError,
    ContentPageSyncRequestResult,
    RequestContentPageSync,
    RequestContentPageSyncInput,
)
from app.social.application.errors import (
    ContentSyncError,
    OAuthProviderError,
    PersistenceConflictError,
)
from app.social.application.incremental_content_sync_requests import (
    RequestIncrementalContentSync,
    RequestIncrementalContentSyncInput,
)
from app.social.application.initial_content_sync_requests import (
    InitialContentSyncRequestError,
    RequestInitialContentSync,
    RequestInitialContentSyncInput,
)

router = APIRouter(prefix="/api/v1/social-accounts", tags=["social-content"])


class SyncSocialAccountContentPageResponse(BaseModel):
    content_item_ids: list[UUID]
    next_cursor: str | None
    created_count: int
    updated_count: int


class RequestSocialAccountContentPageSyncResponse(BaseModel):
    outbox_event_id: UUID
    social_account_id: UUID
    status: str


class RequestInitialSocialAccountContentSyncResponse(BaseModel):
    outbox_event_id: UUID
    social_account_id: UUID
    status: str


class RequestIncrementalSocialAccountContentSyncResponse(BaseModel):
    outbox_event_id: UUID
    social_account_id: UUID
    status: str


class RequestContentMetricsSyncResponse(BaseModel):
    outbox_event_id: UUID
    social_account_id: UUID
    status: str


@router.post(
    "/{social_account_id}/content/sync-page",
    response_model=SyncSocialAccountContentPageResponse,
)
async def sync_social_account_content_page(
    social_account_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        ListAndPersistSocialAccountContentPage,
        Depends(get_list_and_persist_social_account_content_page),
    ],
    cursor: str | None = None,
    page_size: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> SyncSocialAccountContentPageResponse:
    try:
        result = await service.execute(
            ListAndPersistSocialAccountContentPageInput(
                creator_id=creator_id,
                social_account_id=social_account_id,
                cursor=cursor,
                page_size=page_size,
            )
        )
    except (ContentSyncError, OAuthProviderError, PersistenceConflictError) as error:
        raise _content_sync_http_error(error) from error
    return SyncSocialAccountContentPageResponse(
        content_item_ids=[item.id for item in result.content_items],
        next_cursor=result.next_cursor,
        created_count=result.created_count,
        updated_count=result.updated_count,
    )


@router.post(
    "/{social_account_id}/content/sync-page-async",
    response_model=RequestSocialAccountContentPageSyncResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def request_social_account_content_page_sync(
    social_account_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[RequestContentPageSync, Depends(get_request_content_page_sync)],
    cursor: str | None = None,
    page_size: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> RequestSocialAccountContentPageSyncResponse:
    """Queue one bounded page; the outbox dispatcher starts Temporal after commit."""

    try:
        result = await service.execute(
            RequestContentPageSyncInput(
                creator_id=creator_id,
                social_account_id=social_account_id,
                cursor=cursor,
                page_size=page_size,
            )
        )
    except (ContentPageSyncRequestError, PersistenceConflictError) as error:
        raise _content_sync_request_http_error(error) from error
    return _request_response(result)


@router.post(
    "/{social_account_id}/content/initial-sync-async",
    response_model=RequestInitialSocialAccountContentSyncResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def request_initial_social_account_content_sync(
    social_account_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[RequestInitialContentSync, Depends(get_request_initial_content_sync)],
    page_size: Annotated[int | None, Query(ge=1, le=100)] = None,
    max_pages: Annotated[int, Query(ge=1, le=100)] = 10,
) -> RequestInitialSocialAccountContentSyncResponse:
    """Queue a bounded initial sync; the dispatcher starts Temporal after commit."""

    try:
        result = await service.execute(
            RequestInitialContentSyncInput(
                creator_id=creator_id,
                social_account_id=social_account_id,
                page_size=page_size,
                max_pages=max_pages,
            )
        )
    except (InitialContentSyncRequestError, PersistenceConflictError) as error:
        raise _initial_content_sync_request_http_error(error) from error
    return RequestInitialSocialAccountContentSyncResponse(
        outbox_event_id=result.outbox_event_id,
        social_account_id=result.social_account_id,
        status=result.status,
    )


@router.post(
    "/{social_account_id}/content/incremental-sync-async",
    response_model=RequestIncrementalSocialAccountContentSyncResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def request_incremental_social_account_content_sync(
    social_account_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        RequestIncrementalContentSync,
        Depends(get_request_incremental_content_sync),
    ],
    page_size: Annotated[int | None, Query(ge=1, le=100)] = None,
    max_pages: Annotated[int, Query(ge=1, le=100)] = 5,
) -> RequestIncrementalSocialAccountContentSyncResponse:
    try:
        result = await service.execute(
            RequestIncrementalContentSyncInput(
                creator_id=creator_id,
                social_account_id=social_account_id,
                page_size=page_size,
                max_pages=max_pages,
            )
        )
    except (InitialContentSyncRequestError, PersistenceConflictError) as error:
        raise _initial_content_sync_request_http_error(error) from error
    return RequestIncrementalSocialAccountContentSyncResponse(
        outbox_event_id=result.outbox_event_id,
        social_account_id=result.social_account_id,
        status=result.status,
    )


@router.post(
    "/{social_account_id}/metrics/sync-async",
    response_model=RequestContentMetricsSyncResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def request_content_metrics_sync(
    social_account_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[RequestContentMetricsSync, Depends(get_request_content_metrics_sync)],
    max_items: Annotated[int, Query(ge=1, le=50)] = 20,
) -> RequestContentMetricsSyncResponse:
    try:
        result = await service.execute(
            RequestContentMetricsSyncInput(
                creator_id=creator_id, social_account_id=social_account_id, max_items=max_items
            )
        )
    except (InitialContentSyncRequestError, PersistenceConflictError) as error:
        raise _initial_content_sync_request_http_error(error) from error
    return _metrics_sync_response(result)


def _metrics_sync_response(
    result: ContentMetricsSyncRequestResult,
) -> RequestContentMetricsSyncResponse:
    return RequestContentMetricsSyncResponse(
        outbox_event_id=result.outbox_event_id,
        social_account_id=result.social_account_id,
        status=result.status,
    )


def _content_sync_http_error(error: Exception) -> HTTPException:
    if isinstance(error, ContentSyncError):
        if error.kind in {"social_account_not_found", "social_account_not_owned"}:
            return HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Social account not found",
            )
        if error.kind == "access_token_unavailable":
            return HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Connected account token is unavailable",
            )
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Social account content could not be synchronized",
        )
    if isinstance(error, PersistenceConflictError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Social account content could not be persisted",
        )
    if isinstance(error, OAuthProviderError):
        status_code = {
            "invalid_token": 401,
            "permission_denied": 403,
            "provider_unavailable": 503,
            "authentication_or_permission_failure": status.HTTP_403_FORBIDDEN,
            "rate_limited": status.HTTP_429_TOO_MANY_REQUESTS,
            "timeout": status.HTTP_503_SERVICE_UNAVAILABLE,
            "network_failure": status.HTTP_503_SERVICE_UNAVAILABLE,
        }.get(error.kind, status.HTTP_502_BAD_GATEWAY)
        return HTTPException(status_code=status_code, detail="Instagram media listing failed")
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)


def _content_sync_request_http_error(error: Exception) -> HTTPException:
    if isinstance(error, ContentPageSyncRequestError):
        if error.kind in {"social_account_not_found", "social_account_not_owned"}:
            return HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Social account not found",
            )
        if error.kind == "invalid_page_size":
            return HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Invalid page size",
            )
    if isinstance(error, PersistenceConflictError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Social account content sync could not be queued",
        )
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)


def _request_response(
    result: ContentPageSyncRequestResult,
) -> RequestSocialAccountContentPageSyncResponse:
    return RequestSocialAccountContentPageSyncResponse(
        outbox_event_id=result.outbox_event_id,
        social_account_id=result.social_account_id,
        status=result.status,
    )


def _initial_content_sync_request_http_error(error: Exception) -> HTTPException:
    if isinstance(error, InitialContentSyncRequestError):
        if error.kind in {"social_account_not_found", "social_account_not_owned"}:
            return HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Social account not found",
            )
        if error.kind in {"invalid_page_size", "invalid_max_pages"}:
            return HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Invalid initial sync bounds",
            )
    if isinstance(error, PersistenceConflictError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Initial content sync could not be queued",
        )
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
