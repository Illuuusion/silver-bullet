"""One-time explicit ownership for historical artifacts without rewriting their payloads."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

LEGACY_TABLES = (
    "creator_profile_baselines",
    "creator_feature_performance_patterns",
    "content_briefs",
    "content_brief_outcome_snapshots",
    "content_brief_outcome_learnings",
    "creator_strategy_proposals",
    "strategy_drafts",
)


async def bind_first_account_legacy(session: AsyncSession, creator: UUID, account: UUID) -> None:
    # Table names are constants, never user input. Caller holds the Creator lock
    # and has proved this is its sole provider account.
    for table in LEGACY_TABLES:
        await session.execute(
            text(f"""INSERT INTO legacy_artifact_accounts
            SELECT :kind, id, :account FROM {table} WHERE creator_id=:creator
            ON CONFLICT DO NOTHING"""),
            {"kind": table, "account": account, "creator": creator},
        )
