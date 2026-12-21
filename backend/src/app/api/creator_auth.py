"""One operator-issued, expiring bearer credential for the controlled creator MVP."""

import logging
from typing import Annotated, Literal
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, Header, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.creators.models import Creator
from app.infrastructure.database import get_session
from app.social.models import SocialAccount

logger = logging.getLogger(__name__)
bearer = HTTPBearer(auto_error=False)


class CreatorCredential(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    audience: Literal["creator-product-v1"]
    creator_id: UUID


def issue_creator_token(creator_id: UUID, settings: Settings) -> str:
    if settings.creator_auth_key is None:
        raise ValueError("creator auth is not configured")
    return (
        Fernet(settings.creator_auth_key.get_secret_value().encode())
        .encrypt(
            CreatorCredential(audience="creator-product-v1", creator_id=creator_id)
            .model_dump_json()
            .encode()
        )
        .decode()
    )


async def get_creator_id(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    session: Annotated[AsyncSession, Depends(get_session)],
    x_development_creator_id: Annotated[str | None, Header()] = None,
) -> UUID:
    settings = get_settings()
    if settings.legal_onboarding_enabled:
        raise HTTPException(403, "Use browser account authentication")
    if credentials is None:
        if settings.environment == "development" and settings.development_auth_enabled:
            from app.api.dependencies import get_development_creator_id

            creator_id = await get_development_creator_id(x_development_creator_id)
        else:
            logger.info(
                "creator_auth_rejected reason=missing_credential",
                extra={"reason": "missing_credential"},
            )
            raise HTTPException(
                401, "Authentication required", headers={"WWW-Authenticate": "Bearer"}
            )
    else:
        try:
            if settings.creator_auth_key is None or len(credentials.credentials) > 1024:
                raise InvalidToken
            payload = Fernet(settings.creator_auth_key.get_secret_value().encode()).decrypt(
                credentials.credentials.encode(), ttl=settings.creator_auth_ttl_seconds
            )
            creator_id = CreatorCredential.model_validate_json(payload).creator_id
        except (InvalidToken, ValidationError, ValueError) as error:
            logger.info(
                "creator_auth_rejected reason=invalid_credential",
                extra={"reason": "invalid_credential"},
            )
            raise HTTPException(
                401, "Invalid or expired credential", headers={"WWW-Authenticate": "Bearer"}
            ) from error
    if await session.scalar(select(Creator.id).where(Creator.id == creator_id)) is None:
        raise HTTPException(401, "Invalid or expired credential")
    return creator_id


CreatorId = Annotated[UUID, Depends(get_creator_id)]
Session = Annotated[AsyncSession, Depends(get_session)]


async def get_owned_account_id(
    creator_id: CreatorId,
    session: Session,
    x_social_account_id: Annotated[UUID | None, Header()] = None,
    x_development_social_account_id: Annotated[UUID | None, Header()] = None,
) -> UUID:
    settings = get_settings()
    account_id = x_social_account_id
    if (
        account_id is None
        and settings.environment == "development"
        and settings.development_auth_enabled
    ):
        account_id = x_development_social_account_id
    if account_id is None:
        raise HTTPException(400, "Select a social account")
    owned = await session.scalar(
        select(SocialAccount.id).where(
            SocialAccount.id == account_id, SocialAccount.creator_id == creator_id
        )
    )
    if owned is None:
        logger.info("creator_account_rejected", extra={"creator_id": str(creator_id)})
        raise HTTPException(404, "Account or Decision not found")
    return owned


AccountId = Annotated[UUID, Depends(get_owned_account_id)]
