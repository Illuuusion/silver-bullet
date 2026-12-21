"""Cookie-only local Studio HTTP boundary; all commands delegate to persistence use cases."""

from collections.abc import AsyncGenerator
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query

from app.api.account_scope import AccountCreator, AccountMutation
from app.api.session_auth import SessionCreator
from app.config import get_settings
from app.creator_studio.contracts import (
    Analyze,
    Generate,
    SaveNote,
    StudioConflict,
    StudioUnavailable,
)
from app.identity.contracts import AuthenticatedCreator
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.social.application.catalog import CatalogPeriod, CatalogSort

router = APIRouter(prefix="/api/v1/workspace/studio", tags=["creator-studio"])


async def get_studio() -> AsyncGenerator[CreatorStudio]:
    settings = get_settings()
    if not (
        settings.read_only_enabled
        or settings.creator_studio_read_enabled
        or settings.creator_studio_enabled
        or settings.creator_processing_enabled
    ):
        raise HTTPException(404, "Studio unavailable")
    try:
        yield CreatorStudio()
    except StudioConflict:
        raise HTTPException(409, "Studio command conflicts with current state") from None
    except StudioUnavailable:
        raise HTTPException(403, "Studio source or authorization unavailable") from None


Service = Annotated[CreatorStudio, Depends(get_studio)]
Account = Annotated[UUID, Header(alias="X-Social-Account-Id")]


async def studio_mutation(principal: AccountMutation) -> AuthenticatedCreator:
    settings = get_settings()
    if settings.read_only_enabled or not (
        settings.creator_studio_enabled or settings.creator_processing_enabled
    ):
        raise HTTPException(403, "Read-only mode")
    if principal.social_account_id is None:
        raise HTTPException(403, "Connect a social account before creating Studio data")
    return principal


StudioMutation = Annotated[AuthenticatedCreator, Depends(studio_mutation)]


@router.get("/capabilities")
async def capabilities(principal: SessionCreator) -> dict[str, Any]:
    settings = get_settings()
    owned = (
        settings.creator_studio_multi_user_enabled
        or settings.creator_studio_owner_id == principal.principal.user.id
    )
    limit = min(
        settings.content_import_max_items,
        settings.content_import_max_pages * settings.content_import_page_size,
    )
    return {
        "read_only": settings.read_only_enabled,
        "history": owned
        and (
            settings.read_only_enabled
            or settings.creator_studio_read_enabled
            or settings.creator_studio_enabled
            or settings.creator_processing_enabled
        ),
        "imports": owned and not settings.read_only_enabled,
        "notes_write": owned
        and not settings.read_only_enabled
        and (settings.creator_studio_enabled or settings.creator_processing_enabled),
        "generation": owned and settings.creator_studio_enabled,
        "processing": owned and settings.creator_processing_enabled,
        "model": "gemma4:12b",
        "metrics_analysis": owned and settings.closed_team_test_enabled,
        "full_history": owned
        and not settings.read_only_enabled
        and not settings.closed_team_test_enabled,
        "import_depths": [
            size
            for size in (10, 20, 50)
            if size <= min(limit, 20 if settings.closed_team_test_enabled else 50)
        ]
        or [limit],
    }


@router.get("/history")
async def history(
    principal: AccountCreator,
    service: Service,
    cursor: Annotated[str | None, Query(max_length=1024)] = None,
    deleted_cursor: Annotated[str | None, Query(max_length=1024)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 50,
    search: Annotated[str, Query(max_length=200)] = "",
) -> dict[str, Any]:
    try:
        return await service.history(
            principal, cursor=cursor, deleted_cursor=deleted_cursor, limit=limit, search=search
        )
    except ValueError:
        raise HTTPException(400, "Invalid history request") from None


@router.post("/notes")
async def create_note(
    body: SaveNote, principal: StudioMutation, service: Service
) -> dict[str, Any]:
    return await service.save_note(principal, body)


@router.post("/notes/{note_id}/save")
async def save_note(
    note_id: UUID, body: SaveNote, principal: StudioMutation, service: Service
) -> dict[str, Any]:
    return await service.save_note(principal, body, note_id)


@router.get("/notes/{note_id}")
async def detail(note_id: UUID, principal: AccountCreator, service: Service) -> dict[str, Any]:
    return await service.detail(principal, note_id)


@router.post("/notes/{note_id}/generate", status_code=202)
async def generate(
    note_id: UUID, body: Generate, principal: StudioMutation, service: Service
) -> dict[str, Any]:
    if not get_settings().creator_studio_enabled:
        raise HTTPException(404, "Generation unavailable")
    return await service.generate(principal, note_id, body)


@router.post("/notes/{note_id}/delete")
async def delete_note(note_id: UUID, principal: StudioMutation, service: Service) -> dict[str, Any]:
    return await service.delete_note(principal, note_id)


@router.post("/notes/{note_id}/restore")
async def restore_note(
    note_id: UUID, principal: StudioMutation, service: Service
) -> dict[str, Any]:
    return await service.delete_note(principal, note_id, restore=True)


@router.post("/analyze", status_code=202)
async def analyze(
    body: Analyze, account: Account, principal: StudioMutation, service: Service
) -> list[dict[str, Any]]:
    if get_settings().closed_team_test_enabled:
        if len(body.content_ids) != 1:
            raise HTTPException(400, "Select one Reel for metrics analysis")
        return [await service.analyze_metrics(principal, account, body.content_ids[0])]
    if not get_settings().creator_processing_enabled:
        raise HTTPException(404, "Processing unavailable")
    return await service.analyze(principal, account, body.content_ids)


@router.get("/reels")
async def reels(
    account: Account,
    principal: AccountCreator,
    service: Service,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=5, le=50)] = 50,
    sort: CatalogSort = "newest",
    period: CatalogPeriod = "all",
) -> dict[str, Any]:
    if limit not in (5, 10, 20, 50):
        raise HTTPException(422, "Unsupported selection size")
    return await service.reels(principal, account, offset, limit=limit, sort=sort, period=period)


@router.post("/jobs/{job_id}/cancel")
async def cancel(job_id: UUID, principal: StudioMutation, service: Service) -> dict[str, Any]:
    return await service.cancel(principal, job_id)
