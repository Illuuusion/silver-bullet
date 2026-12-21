"""Bounded, safe canonical account choices for the authenticated creator."""

from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.social.models import SocialAccount


class CreatorAccountV1(BaseModel):
    social_account_id: UUID
    platform: str
    username: str | None


class ListCreatorAccounts:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def execute(self, creator_id: UUID) -> list[CreatorAccountV1]:
        rows = (
            await self._session.scalars(
                select(SocialAccount)
                .where(SocialAccount.creator_id == creator_id)
                .order_by(SocialAccount.id)
                .limit(100)
            )
        ).all()
        return [
            CreatorAccountV1(
                social_account_id=row.id, platform=row.platform.value, username=row.handle
            )
            for row in rows
        ]
