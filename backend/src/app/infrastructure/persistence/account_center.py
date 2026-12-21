"""Workspace is the existing owned Creator anchor; never reparent historical data."""

from dataclasses import asdict
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.creators.models import Creator
from app.identity.contracts import AuthenticatedCreator
from app.identity.models import WorkspacePreference
from app.infrastructure.persistence.browser_connections import (
    SqlAlchemyBrowserConnectionPersistence,
)
from app.social.import_models import RecentContentImport
from app.social.models import SocialAccount, SocialConnection


class AccountUnavailable(Exception):
    pass


async def resolve_account(
    session: AsyncSession, principal: AuthenticatedCreator, requested: UUID | None = None
) -> UUID | None:
    accounts = list(
        await session.scalars(
            select(SocialAccount.id)
            .join(Creator)
            .where(
                Creator.id == principal.creator.id,
                Creator.owner_user_id == principal.principal.user.id,
            )
            .order_by(SocialAccount.created_at, SocialAccount.id)
        )
    )
    if requested is not None:
        if requested not in accounts:
            raise AccountUnavailable
        return requested
    if len(accounts) > 1:
        # A remembered preference is for bootstrap only. Requests must pin their
        # account so another tab cannot change the destination of an in-flight write.
        raise AccountUnavailable
    return accounts[0] if accounts else None


async def list_accounts(
    session: AsyncSession,
    principal: AuthenticatedCreator,
    persistence: SqlAlchemyBrowserConnectionPersistence,
) -> dict[str, object]:
    rows = (
        await session.execute(
            select(SocialAccount, SocialConnection)
            .select_from(SocialAccount)
            .join(Creator, Creator.id == SocialAccount.creator_id)
            .outerjoin(SocialConnection, SocialConnection.social_account_id == SocialAccount.id)
            .where(
                Creator.id == principal.creator.id,
                Creator.owner_user_id == principal.principal.user.id,
            )
            .order_by(SocialAccount.created_at, SocialAccount.id)
        )
    ).all()
    items: list[dict[str, object]] = []
    for account, connection in rows:
        synced = await session.scalar(
            select(func.max(RecentContentImport.completed_at)).where(
                RecentContentImport.social_account_id == account.id
            )
        )
        status = await persistence.project_connection(session, connection, account.platform.value)
        items.append(
            {
                **asdict(status),
                "social_account_id": account.id,
                "username": account.handle,
                "display_name": account.display_name,
                "platform": account.platform.value,
                "avatar_url": f"/api/workspace/accounts/{account.id}/avatar"
                if account.platform.value == "instagram"
                else None,
                "last_sync_at": synced,
            }
        )
    preference = await session.get(WorkspacePreference, principal.principal.user.id)
    available = {item["social_account_id"] for item in items}
    active = (
        preference.social_account_id
        if preference and preference.social_account_id in available
        else (items[0]["social_account_id"] if items else None)
    )
    return {"workspace_id": principal.creator.id, "active_account_id": active, "accounts": items}


async def remember_account(
    session: AsyncSession, principal: AuthenticatedCreator, account: UUID
) -> None:
    await resolve_account(session, principal, account)
    await session.execute(
        insert(WorkspacePreference)
        .values(user_id=principal.principal.user.id, social_account_id=account)
        .on_conflict_do_update(
            index_elements=[WorkspacePreference.user_id], set_={"social_account_id": account}
        )
    )
    await session.commit()
