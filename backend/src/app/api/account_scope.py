"""Explicit browser request scope; a preference never authorizes a resource."""

from dataclasses import replace
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.session_auth import SessionCreator, SessionMutation
from app.identity.contracts import AuthenticatedCreator
from app.infrastructure.database import get_session
from app.infrastructure.persistence.account_center import AccountUnavailable, resolve_account


async def scoped_principal(
    principal: SessionCreator,
    session: Annotated[AsyncSession, Depends(get_session)],
    x_social_account_id: Annotated[UUID | None, Header()] = None,
) -> AuthenticatedCreator:
    try:
        account = await resolve_account(session, principal, x_social_account_id)
    except AccountUnavailable:
        raise HTTPException(404, "Account unavailable") from None
    return replace(principal, social_account_id=account)


async def scoped_mutation(
    principal: SessionMutation,
    scoped: Annotated[AuthenticatedCreator, Depends(scoped_principal)],
) -> AuthenticatedCreator:
    del principal
    return scoped


AccountCreator = Annotated[AuthenticatedCreator, Depends(scoped_principal)]
AccountMutation = Annotated[AuthenticatedCreator, Depends(scoped_mutation)]


async def connection_status_principal(
    request: Request,
    principal: SessionCreator,
    session: Annotated[AsyncSession, Depends(get_session)],
    x_social_account_id: Annotated[UUID | None, Header()] = None,
) -> AuthenticatedCreator:
    # Callback reconciliation is session + operation scoped; it must also work
    # before the browser has selected the newly connected account.
    if request.headers.get("x-oauth-operation") is not None and x_social_account_id is None:
        return principal
    scoped = await scoped_principal(principal, session, x_social_account_id)
    if x_social_account_id is None and scoped.social_account_id is not None:
        raise HTTPException(400, "Explicit account required")
    return scoped


ConnectionStatusCreator = Annotated[AuthenticatedCreator, Depends(connection_status_principal)]
