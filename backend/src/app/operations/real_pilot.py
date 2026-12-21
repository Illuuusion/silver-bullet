"""Offline operations for one explicitly bound real-user dataset; no web routes."""

import json
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.content.models import ContentItem, MetricSnapshot
from app.creators.models import Creator
from app.identity.application import IdentityService
from app.identity.models import User
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.decisions import DecisionRow
from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository
from app.infrastructure.persistence.pilot_access import PilotAccess
from app.infrastructure.persistence.runtime_state import VaultSecret
from app.infrastructure.persistence.studio_models import ReelProfileRow, ScriptRevision, StudioNote
from app.planning.models import ContentBrief
from app.social.models import SocialAccount, SocialConnection, SocialConnectionStatus


async def verify_dataset(dataset: str, *, initialize: bool = False) -> None:
    settings = get_settings()
    url = make_url(settings.database_url)
    if (
        not settings.real_user_pilot_enabled
        or url.drivername != "postgresql+asyncpg"
        or url.username != "sb_real"
        or url.database != "sb_real"
        or url.host is not None
        or url.password is not None
        or dict(url.query) != {"host": "/run/pilot-db"}
    ):
        raise ValueError("Dedicated real-pilot socket database required")
    UUID(dataset)
    expected = {"schema": "silver-bullet-real-pilot-v1", "dataset": dataset}
    async with engine.begin() as connection:
        raw = await connection.scalar(
            text(
                "SELECT shobj_description(oid,'pg_database') FROM pg_database "
                "WHERE datname=current_database()"
            )
        )
        if initialize and raw is None:
            count = await connection.scalar(text("SELECT count(*) FROM users"))
            if count != 0:
                raise ValueError("Only an empty new dataset may be initialized")
            comment = json.dumps(expected)
            await connection.execute(text(f"COMMENT ON DATABASE sb_real IS '{comment}'"))
        elif json.loads(raw or "null") != expected:
            raise ValueError("Dataset identity mismatch")


async def retire_connections(
    *, revoke_user: bool, sessions: async_sessionmaker[AsyncSession] = SessionLocal
) -> None:
    async with sessions.begin() as session:
        users = tuple(await session.scalars(select(User).with_for_update()))
        if len(users) != 1:
            raise ValueError("Exactly one admitted user required")
        user = users[0]
        creators = tuple(
            await session.scalars(
                select(Creator.id).where(Creator.owner_user_id == user.id).with_for_update()
            )
        )
        if len(creators) != 1:
            raise ValueError("Exactly one owned creator required")
        connections = await session.scalars(
            select(SocialConnection)
            .where(SocialConnection.creator_id == creators[0])
            .with_for_update()
        )
        now = datetime.now(UTC)
        for connection in connections:
            for reference in (
                connection.access_token_secret_ref,
                connection.refresh_token_secret_ref,
            ):
                if reference:
                    secret = await session.get(VaultSecret, UUID(reference))
                    if secret is not None:
                        secret.deleted_at = now
                        secret.ciphertext = b""
            connection.access_token_secret_ref = None
            connection.refresh_token_secret_ref = None
            connection.status = SocialConnectionStatus.DISCONNECTED
            connection.disconnected_at = now
            connection.authorization_generation += 1
        if revoke_user:
            await IdentityService(SqlAlchemyIdentityRepository(session)).revoke_all_sessions(
                user.id
            )
            user.status = "disabled"
            await session.execute(
                text("UPDATE pilot_access SET revoked_at=:now WHERE user_id=:user"),
                {"now": now, "user": user.id},
            )


async def operate(action: str, dataset: str) -> dict[str, object]:
    await verify_dataset(dataset, initialize=action == "initialize")
    if action == "provision":
        return {"invitation": await PilotAccess().provision_real("tester")}
    if action in {"revoke", "disconnect"}:
        await retire_connections(revoke_user=action == "revoke")
    if action == "export":
        async with SessionLocal() as session:
            users = tuple(await session.scalars(select(User.id)))
            if len(users) != 1:
                raise ValueError("Exactly one user required")
            creator = await session.scalar(
                select(Creator.id).where(Creator.owner_user_id == users[0])
            )
            drafts = await session.scalars(
                select(ContentBrief)
                .where(ContentBrief.creator_id == creator)
                .order_by(ContentBrief.created_at)
            )
            fields = (
                "id",
                "version",
                "objective",
                "concept",
                "hook",
                "intended_content_format",
                "creator_context",
                "production_plan",
                "created_at",
            )
            profiles = (
                (
                    await session.execute(
                        select(
                            SocialAccount.id,
                            SocialAccount.external_account_id,
                            SocialAccount.handle,
                            SocialAccount.display_name,
                            SocialAccount.account_type,
                            SocialAccount.fetched_at,
                        ).where(SocialAccount.creator_id == creator)
                    )
                )
                .mappings()
                .all()
            )
            reels = (
                (
                    await session.execute(
                        select(
                            ContentItem.id,
                            ContentItem.external_content_id,
                            ContentItem.caption,
                            ContentItem.published_at,
                            ContentItem.duration_seconds,
                            ContentItem.fetched_at,
                        )
                        .join(SocialAccount)
                        .where(SocialAccount.creator_id == creator)
                    )
                )
                .mappings()
                .all()
            )
            metrics = (
                (
                    await session.execute(
                        select(
                            MetricSnapshot.content_item_id,
                            MetricSnapshot.metric_name,
                            MetricSnapshot.metric_value,
                            MetricSnapshot.observed_at,
                            MetricSnapshot.fetched_at,
                        )
                        .join(ContentItem)
                        .join(SocialAccount)
                        .where(SocialAccount.creator_id == creator)
                    )
                )
                .mappings()
                .all()
            )
            decisions = (
                (
                    await session.execute(
                        select(
                            DecisionRow.decision_id,
                            DecisionRow.output_json,
                            DecisionRow.producer_json,
                            DecisionRow.generated_at,
                        ).where(DecisionRow.creator_id == creator)
                    )
                )
                .mappings()
                .all()
            )
            return {
                "schema": "silver-bullet-real-user-export-v1",
                "drafts": [{field: getattr(draft, field) for field in fields} for draft in drafts],
                "profiles": [dict(row) for row in profiles],
                "reels": [dict(row) for row in reels],
                "metrics": [dict(row) for row in metrics],
                "decisions": [dict(row) for row in decisions],
                "studio": {
                    table.__tablename__: [
                        {
                            column.name: getattr(row, column.name)
                            for column in table.__table__.columns
                        }
                        for row in await session.scalars(
                            select(table).where(table.creator_id == creator)
                        )
                    ]
                    for table in (StudioNote, ScriptRevision, ReelProfileRow)
                },
                "exclusions": ["credentials", "sessions", "raw provider payloads", "media bytes"],
            }
    async with engine.connect() as connection:
        users = await connection.scalar(text("SELECT count(*) FROM users"))
        content = await connection.scalar(text("SELECT count(*) FROM content_items"))
        drafts = await connection.scalar(text("SELECT count(*) FROM content_briefs"))
    return {"dataset_verified": True, "users": users, "content": content, "drafts": drafts}
