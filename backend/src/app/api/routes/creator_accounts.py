"""Bounded account selection; no account management."""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.creator_auth import CreatorId, Session
from app.infrastructure.persistence.creator_accounts import CreatorAccountV1, ListCreatorAccounts

router = APIRouter(prefix="/api/v1/creator-accounts", tags=["creator-accounts"])


def get_account_service(session: Session) -> ListCreatorAccounts:
    return ListCreatorAccounts(session)


Service = Annotated[ListCreatorAccounts, Depends(get_account_service)]


@router.get("", response_model=list[CreatorAccountV1])
async def owned_accounts(creator_id: CreatorId, service: Service) -> list[CreatorAccountV1]:
    return await service.execute(creator_id)
