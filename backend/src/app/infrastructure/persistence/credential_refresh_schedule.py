"""Bounded reconciliation writes safe maintenance intents transactionally."""

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta

from sqlalchemy import String, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.creators.models import Creator
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.credential_refresh import POLICY, CredentialRefresh
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.social.models import SocialConnection, SocialConnectionStatus
from app.workflows.credential_refresh import (
    REFRESH_REQUESTED,
    CredentialRefreshInput,
    credential_refresh_workflow_id,
)


async def enqueue_refreshes(sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> int:
    async with sessions() as session:
        now = await session.scalar(text("SELECT clock_timestamp()"))
        assert isinstance(now, datetime)
        # Includes expired rows: their activity marks expiry without calling the provider.
        rows = (
            await session.execute(
                select(SocialConnection, Creator.owner_user_id)
                .join(Creator, Creator.id == SocialConnection.creator_id)
                .where(
                    SocialConnection.status == SocialConnectionStatus.ACTIVE,
                    SocialConnection.credential_kind == "long_lived",
                    SocialConnection.credential_issued_at.is_not(None),
                    SocialConnection.access_token_expires_at <= now + timedelta(days=15),
                    Creator.owner_user_id.is_not(None),
                    ~select(OutboxEvent.id)
                    .where(
                        OutboxEvent.event_type == REFRESH_REQUESTED,
                        OutboxEvent.deduplication_key
                        == (
                            "credential-refresh:"
                            + SocialConnection.id.cast(String)
                            + ":"
                            + SocialConnection.authorization_generation.cast(String)
                        ),
                    )
                    .exists(),
                )
                .limit(100)
            )
        ).all()
        count = 0
        for row, owner in rows:
            lifetime = CredentialRefresh.lifetime(row)
            if lifetime is None or owner is None:
                continue
            plan = POLICY.plan(lifetime, now=now, last_failure_at=row.refresh_failed_at)
            data = CredentialRefreshInput(
                connection_id=row.id, owner_id=owner, generation=row.authorization_generation
            )
            result = await session.execute(
                insert(OutboxEvent)
                .values(
                    event_type=REFRESH_REQUESTED,
                    aggregate_id=row.id,
                    deduplication_key=credential_refresh_workflow_id(data),
                    payload={
                        "connection_id": str(row.id),
                        "owner_id": str(owner),
                        "generation": data.generation,
                    },
                    available_at=plan.next_attempt_at or now,
                )
                .on_conflict_do_nothing()
                .returning(OutboxEvent.id)
            )
            count += int(result.scalar_one_or_none() is not None)
        await session.commit()
        return count


async def run_refresh_schedule() -> None:
    while True:
        with suppress(Exception):
            await enqueue_refreshes()
        await asyncio.sleep(60)
