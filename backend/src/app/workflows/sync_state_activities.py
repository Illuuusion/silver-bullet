"""Database side effects for durable content reconciliation state."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.infrastructure.database import SessionLocal
from app.social.models import SocialAccountSyncState
from app.workflows.sync_state import (
    COMPLETE_CONTENT_SYNC_STATE_ACTIVITY,
    LOAD_CONTENT_SYNC_STATE_ACTIVITY,
    CompleteContentSyncStateInput,
    ContentSyncStateSnapshot,
)


class ContentSyncStateActivities:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    @activity.defn(name=LOAD_CONTENT_SYNC_STATE_ACTIVITY)
    async def load_content_sync_state(self, social_account_id: UUID) -> ContentSyncStateSnapshot:
        async with self._session_factory() as session:
            state = await session.scalar(
                select(SocialAccountSyncState).where(
                    SocialAccountSyncState.social_account_id == social_account_id,
                    SocialAccountSyncState.sync_kind == "content",
                )
            )
            return ContentSyncStateSnapshot(
                latest_known_provider_content_id=(
                    state.latest_known_provider_content_id if state is not None else None
                )
            )

    @activity.defn(name=COMPLETE_CONTENT_SYNC_STATE_ACTIVITY)
    async def complete_content_sync_state(self, data: CompleteContentSyncStateInput) -> None:
        now = datetime.now(UTC)
        async with self._session_factory() as session:
            state = await session.scalar(
                select(SocialAccountSyncState)
                .where(
                    SocialAccountSyncState.social_account_id == data.social_account_id,
                    SocialAccountSyncState.sync_kind == "content",
                )
                .with_for_update()
            )
            if state is None:
                state = SocialAccountSyncState(
                    social_account_id=data.social_account_id,
                    sync_kind="content",
                )
                session.add(state)
            state.last_started_sync_at = now
            state.last_successful_sync_at = now
            if data.latest_known_provider_content_id is not None:
                state.latest_known_provider_content_id = data.latest_known_provider_content_id
            state.last_result = {
                "pages_processed": data.pages_processed,
                "created_count": data.created_count,
                "updated_count": data.updated_count,
            }
            await session.commit()
