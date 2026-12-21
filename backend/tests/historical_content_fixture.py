"""SQL fixtures restricted to columns present in the original content schema."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def insert_historical_content(
    session: AsyncSession,
    *,
    creator_id: UUID,
    account_id: UUID,
    item_id: UUID,
    fetched_at: datetime,
) -> None:
    # Current ORM defaults include ownership/onboarding columns added after 0024.
    await session.execute(
        text("INSERT INTO creators (id, display_name) VALUES (:id, 'Migration fixture')"),
        {"id": creator_id},
    )
    await session.execute(
        text(
            "INSERT INTO social_accounts "
            "(id, creator_id, platform, external_account_id, raw_payload, fetched_at) "
            "VALUES (:id, :creator, 'instagram', :external, '{}', :now)"
        ),
        {"id": account_id, "creator": creator_id, "external": str(account_id), "now": fetched_at},
    )
    await session.execute(
        text(
            "INSERT INTO content_items "
            "(id, social_account_id, platform, external_content_id, kind, raw_payload, fetched_at) "
            "VALUES (:id, :account, 'instagram', :external, 'short_video', '{}', :now)"
        ),
        {"id": item_id, "account": account_id, "external": str(item_id), "now": fetched_at},
    )
