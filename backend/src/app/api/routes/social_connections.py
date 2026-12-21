"""Cookie-only browser social authorization; every durable action is an explicit POST."""

import re
from dataclasses import asdict
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.account_scope import AccountMutation, ConnectionStatusCreator
from app.api.browser_connections import (
    get_browser_connections,
    get_browser_persistence,
    get_browser_provider,
)
from app.api.oauth_requests import oauth_body as _body
from app.api.oauth_requests import oauth_failure as _failure
from app.api.session_auth import SessionMutation
from app.identity.contracts import AuthenticatedCreator
from app.infrastructure.persistence.browser_connections import (
    SqlAlchemyBrowserConnectionPersistence,
)
from app.infrastructure.platforms.instagram.mock_connection import MockInstagramConnectionProvider
from app.social.application.browser_connections import BrowserSocialConnections, ConnectionActor
from app.social.application.errors import (
    OAuthProviderError,
    OAuthStateError,
    OAuthStateStoreUnavailableError,
    PersistenceConflictError,
)

router = APIRouter(prefix="/api/v1/social-connections/instagram", tags=["social-connections"])
Service = Annotated[BrowserSocialConnections, Depends(get_browser_connections)]
Persistence = Annotated[SqlAlchemyBrowserConnectionPersistence, Depends(get_browser_persistence)]


def _actor(principal: AuthenticatedCreator) -> ConnectionActor:
    return ConnectionActor(
        user_id=principal.principal.user.id,
        session_id=principal.principal.session.id,
        creator_id=principal.creator.id,
        social_account_id=principal.social_account_id,
    )


@router.post("/start")
async def start_instagram_connection(
    request: Request,
    principal: AccountMutation,
    service: Service,
) -> dict[str, str]:
    if request.query_params or await request.body():
        raise HTTPException(400, "This action has no request parameters")
    try:
        result = await service.start(_actor(principal))
    except (OAuthProviderError, OAuthStateStoreUnavailableError) as error:
        raise _failure(error) from None
    return {
        "authorization_url": result.authorization_url,
        "provider": "instagram",
        "expires_at": result.expires_at.isoformat(),
    }


@router.post("/add")
async def add_instagram_connection(
    request: Request, principal: SessionMutation, service: Service
) -> dict[str, str]:
    if request.query_params or await request.body():
        raise HTTPException(400, "This action has no request parameters")
    try:
        result = await service.start(_actor(principal), add_new=True)
    except (OAuthProviderError, OAuthStateStoreUnavailableError) as error:
        raise _failure(error) from None
    return {
        "authorization_url": result.authorization_url,
        "provider": "instagram",
        "expires_at": result.expires_at.isoformat(),
    }


@router.post("/complete")
async def complete_instagram_connection(
    request: Request,
    principal: SessionMutation,
    service: Service,
) -> dict[str, object]:
    body = await _body(request, complete=True)
    try:
        return asdict(
            await service.complete(_actor(principal), state=body["state"], code=body["code"])
        )
    except (
        OAuthProviderError,
        OAuthStateError,
        OAuthStateStoreUnavailableError,
        PersistenceConflictError,
    ) as error:
        raise _failure(error) from None


@router.get("/status")
async def instagram_status(
    request: Request,
    principal: ConnectionStatusCreator,
    persistence: Persistence,
) -> dict[str, object]:
    if request.query_params:
        raise HTTPException(400, "Invalid status request")
    operation = request.headers.get("x-oauth-operation")
    if operation is not None:
        if re.fullmatch(r"[0-9a-f]{64}", operation) is None:
            raise HTTPException(400, "Invalid operation")
        return await persistence.reconcile(_actor(principal), "instagram", operation)
    return asdict(await persistence.status(_actor(principal), "instagram"))


@router.post("/{connection_id}/disconnect")
async def disconnect_instagram(
    request: Request,
    connection_id: str,
    principal: AccountMutation,
    persistence: Persistence,
) -> dict[str, object]:
    if request.query_params or await request.body():
        raise HTTPException(400, "This action has no request parameters")
    try:
        identity = UUID(connection_id)
    except ValueError:
        raise HTTPException(400, "Connection unavailable") from None
    try:
        return asdict(await persistence.disconnect(_actor(principal), "instagram", identity))
    except (OAuthStateError, PersistenceConflictError) as error:
        raise _failure(error) from None


@router.post("/mock/consent")
async def mock_consent(request: Request, principal: SessionMutation) -> dict[str, str]:
    del principal
    provider = get_browser_provider()
    if not isinstance(provider, MockInstagramConnectionProvider):
        raise HTTPException(404, "Not found")
    body = await _body(request, complete=False)
    try:
        return {"callback_url": provider.consent(body["state"])}
    except OAuthProviderError as error:
        raise _failure(error) from None
