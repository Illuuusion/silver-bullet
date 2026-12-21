"""Cookie-only owned-account import API; no browser-controlled creator or provider IDs."""

from dataclasses import asdict
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.dependencies import get_canonical_read_service
from app.api.recent_import import get_recent_import
from app.api.routes.canonical_reads import ContentResponse
from app.api.session_auth import SessionCreator, SessionMutation
from app.config import get_settings
from app.social.application.errors import ContentSyncError
from app.social.application.read import CanonicalReadService
from app.social.application.recent_import import RecentContentImport

router = APIRouter(prefix="/api/v1/social-accounts/instagram", tags=["content-import"])
Service = Annotated[RecentContentImport, Depends(get_recent_import)]


class ImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_items: int | None = Field(default=None, ge=1, le=50, strict=True)
    continue_older: bool = False
    catalog_only: bool = False
    full_history: bool = False


@router.get("/{account_id}/imported-content", response_model=list[ContentResponse])
async def imported_content(
    account_id: UUID,
    principal: SessionCreator,
    reader: Annotated[CanonicalReadService, Depends(get_canonical_read_service)],
) -> list[ContentResponse]:
    return [
        ContentResponse(**asdict(item))
        for item in await reader.list_content(principal.creator.id, account_id, 50, 0)
    ]


@router.post("/{account_id}/import", status_code=202)
async def start_import(
    request: Request,
    account_id: UUID,
    principal: SessionMutation,
    service: Service,
    body: ImportRequest | None = None,
) -> dict[str, object]:
    if request.query_params:
        raise HTTPException(400, "Invalid import request")
    if get_settings().closed_team_test_enabled and (
        body is None
        or not body.catalog_only
        or body.full_history
        or body.max_items is None
        or body.max_items > 20
    ):
        raise HTTPException(400, "Team imports require catalog_only and at most 20 Reels")
    try:
        return asdict(
            await service.start(
                principal.creator.id,
                account_id,
                max_items=body.max_items if body else None,
                continue_older=body.continue_older if body else False,
                catalog_only=body.catalog_only if body else False,
                full_history=body.full_history if body else False,
            )
        )
    except ContentSyncError as error:
        if error.kind in {
            "import_queue_full",
            "rate_limited",
            "authorization_required",
            "continuation_unavailable",
        }:
            raise HTTPException(409, error.kind) from None
        raise HTTPException(409, "Account unavailable or authorization required") from None


@router.post("/{account_id}/import-pause")
async def pause_import(
    request: Request, account_id: UUID, principal: SessionMutation, service: Service
) -> dict[str, object]:
    if request.query_params:
        raise HTTPException(400, "Invalid pause request")
    try:
        return asdict(await service.pause(principal.creator.id, account_id))
    except ContentSyncError:
        raise HTTPException(404, "Account unavailable") from None


@router.get("/{account_id}/import-status")
async def import_status(
    request: Request, account_id: UUID, principal: SessionCreator, service: Service
) -> dict[str, object]:
    if request.query_params:
        raise HTTPException(400, "Invalid status request")
    try:
        return asdict(await service.status(principal.creator.id, account_id))
    except ContentSyncError:
        raise HTTPException(404, "Account unavailable") from None
