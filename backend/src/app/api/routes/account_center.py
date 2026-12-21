"""Single-owner Workspace connection management. OAuth content access is not login."""

from functools import lru_cache
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from app.api.browser_connections import get_browser_persistence, get_browser_provider
from app.api.dependencies import get_runtime_token_vault
from app.api.session_auth import SessionCreator, SessionMutation
from app.config import get_settings
from app.infrastructure.account_avatar import ReadAccountAvatar
from app.infrastructure.database import get_session
from app.infrastructure.object_storage import S3ObjectStorage
from app.infrastructure.persistence.account_center import (
    AccountUnavailable,
    list_accounts,
    remember_account,
)
from app.infrastructure.persistence.browser_connections import (
    SqlAlchemyBrowserConnectionPersistence,
)
from app.infrastructure.read_only_media import LocalImageSnapshot

router = APIRouter(prefix="/api/v1/workspace/accounts", tags=["account-center"])
Session = Annotated[AsyncSession, Depends(get_session)]
Persistence = Annotated[SqlAlchemyBrowserConnectionPersistence, Depends(get_browser_persistence)]


@lru_cache
def get_account_avatar() -> ReadAccountAvatar:
    settings = get_settings()
    if settings.read_only_enabled:
        return ReadAccountAvatar(storage=LocalImageSnapshot(settings.read_only_media_root))
    return ReadAccountAvatar(
        provider=get_browser_provider(),
        vault=get_runtime_token_vault(),
        storage=S3ObjectStorage(
            endpoint_url=settings.s3_endpoint_url,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key,
            bucket=settings.s3_bucket,
        ),
    )


@router.get("/{account_id}/avatar")
async def account_avatar(
    account_id: UUID,
    principal: SessionCreator,
    service: Annotated[ReadAccountAvatar, Depends(get_account_avatar)],
) -> Response:
    result = await service.execute(principal, account_id)
    if result is None:
        raise HTTPException(404, "Avatar unavailable")
    data, content_type = result
    return Response(
        data,
        media_type=content_type,
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("")
async def accounts(
    request: Request, principal: SessionCreator, session: Session, persistence: Persistence
) -> dict[str, object]:
    if request.query_params:
        raise HTTPException(400, "Invalid account request")
    return await list_accounts(session, principal, persistence)


@router.post("/{account_id}/select")
async def select_account(
    account_id: UUID, request: Request, principal: SessionMutation, session: Session
) -> dict[str, UUID]:
    if request.query_params or await request.body():
        raise HTTPException(400, "Invalid selection")
    try:
        await remember_account(session, principal, account_id)
    except AccountUnavailable:
        raise HTTPException(404, "Account unavailable") from None
    return {"social_account_id": account_id}
