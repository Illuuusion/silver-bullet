"""Workspace-scoped link storage. No provider clients or media acquisition dependencies."""

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from app.creator_studio.contracts import StudioConflict, StudioUnavailable
from app.creators.models import Creator
from app.identity.contracts import AuthenticatedCreator
from app.identity.models import User, UserSession
from app.infrastructure.database import Base, SessionLocal
from app.trends.library import (
    Category,
    EditTrend,
    IdeaWriter,
    LibraryNote,
    Platform,
    SaveTrend,
    creative_note,
    publication_url,
)


class SavedTrend(Base):
    __tablename__ = "saved_trends"
    __table_args__ = (
        UniqueConstraint(
            "creator_id", "platform", "publication_id", name="saved_trends_publication"
        ),
        CheckConstraint("platform IN ('instagram','tiktok')", name="saved_trends_platform"),
        CheckConstraint(
            "category IN ('study','work','humor','lifestyle','creativity','other')",
            name="saved_trends_category",
        ),
        CheckConstraint("version>=1", name="saved_trends_version"),
        CheckConstraint("jsonb_typeof(hashtags)='array'", name="saved_trends_hashtags"),
        Index("saved_trends_workspace_date", "creator_id", "created_at", "id"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"))
    platform: Mapped[str] = mapped_column(String(16))
    publication_id: Mapped[str] = mapped_column(String(64))
    original_url: Mapped[str] = mapped_column(String(2048))
    canonical_url: Mapped[str] = mapped_column(String(2048))
    category: Mapped[str] = mapped_column(String(16))
    topic: Mapped[str] = mapped_column(String(120))
    hashtags: Mapped[list[str]] = mapped_column(JSONB)
    description: Mapped[str] = mapped_column(String(1500))
    technique: Mapped[str] = mapped_column(String(500))
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )


def view(row: SavedTrend) -> dict[str, Any]:
    return {
        key: getattr(row, key)
        for key in (
            "id",
            "platform",
            "original_url",
            "canonical_url",
            "category",
            "topic",
            "hashtags",
            "description",
            "technique",
            "version",
            "created_at",
            "updated_at",
        )
    }


class TrendLibrary:
    def __init__(self, sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self.sessions = sessions

    async def authorize(
        self, session: AsyncSession, principal: AuthenticatedCreator, *, lock: bool = True
    ) -> None:
        # Revalidate and serialize with logout/Workspace deletion inside each transaction.
        user_query = select(User).where(User.id == principal.principal.user.id)
        user = await session.scalar(user_query.with_for_update() if lock else user_query)
        login_query = select(UserSession).where(
            UserSession.id == principal.principal.session.id,
            UserSession.user_id == principal.principal.user.id,
        )
        login = await session.scalar(login_query.with_for_update() if lock else login_query)
        creator_query = select(Creator).where(
            Creator.id == principal.creator.id,
            Creator.owner_user_id == principal.principal.user.id,
        )
        creator = await session.scalar(creator_query.with_for_update() if lock else creator_query)
        now = await session.scalar(select(func.clock_timestamp()))
        if (
            user is None
            or user.status != "active"
            or creator is None
            or login is None
            or now is None
            or login.revoked_at is not None
            or login.expires_at <= now
            or login.authenticated_at > now
        ):
            raise StudioUnavailable("workspace_unavailable")

    async def listing(
        self,
        principal: AuthenticatedCreator,
        *,
        search: str = "",
        category: Category | None = None,
        platform: Platform | None = None,
        order: Literal["newest", "oldest"] = "newest",
        offset: int = 0,
        limit: int = 24,
    ) -> dict[str, Any]:
        async with self.sessions.begin() as session:
            await self.authorize(session, principal, lock=False)
            query = select(SavedTrend).where(SavedTrend.creator_id == principal.creator.id)
            if category:
                query = query.where(SavedTrend.category == category)
            if platform:
                query = query.where(SavedTrend.platform == platform)
            if search:
                haystack = func.lower(
                    func.concat_ws(
                        " ",
                        SavedTrend.topic,
                        SavedTrend.description,
                        SavedTrend.technique,
                        SavedTrend.original_url,
                        SavedTrend.hashtags,
                    )
                )
                # Keep RU search case-insensitive even in a PostgreSQL C-locale preview.
                haystack = func.translate(
                    haystack,
                    "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ",
                    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                )
                query = query.where(haystack.contains(search.lower(), autoescape=True))
            total = await session.scalar(select(func.count()).select_from(query.subquery()))
            ordering = (
                (SavedTrend.created_at.desc(), SavedTrend.id.desc())
                if order == "newest"
                else (SavedTrend.created_at.asc(), SavedTrend.id.asc())
            )
            rows = await session.scalars(query.order_by(*ordering).offset(offset).limit(limit))
            return {"items": [view(row) for row in rows], "total": total, "offset": offset}

    async def create(self, principal: AuthenticatedCreator, body: SaveTrend) -> dict[str, Any]:
        platform, post, canonical = publication_url(body.url)
        async with self.sessions.begin() as session:
            await self.authorize(session, principal)
            existing = await session.scalar(
                select(SavedTrend).where(
                    SavedTrend.creator_id == principal.creator.id,
                    SavedTrend.platform == platform,
                    SavedTrend.publication_id == post,
                )
            )
            if existing:
                raise StudioConflict("trend_already_saved")
            row = SavedTrend(
                creator_id=principal.creator.id,
                platform=platform,
                publication_id=post,
                original_url=body.url,
                canonical_url=canonical,
                **body.model_dump(exclude={"url"}),
            )
            session.add(row)
            await session.flush()
            return view(row)

    async def owned(
        self, session: AsyncSession, principal: AuthenticatedCreator, item: UUID
    ) -> SavedTrend:
        row = await session.scalar(
            select(SavedTrend)
            .where(SavedTrend.id == item, SavedTrend.creator_id == principal.creator.id)
            .with_for_update()
        )
        if row is None:
            raise StudioUnavailable("trend_unavailable")
        return row

    async def edit(
        self, principal: AuthenticatedCreator, item: UUID, body: EditTrend
    ) -> dict[str, Any]:
        async with self.sessions.begin() as session:
            await self.authorize(session, principal)
            row = await self.owned(session, principal, item)
            if row.version != body.version:
                raise StudioConflict("stale_trend")
            for key, value in body.model_dump(exclude={"version"}).items():
                setattr(row, key, value)
            row.version += 1
            row.updated_at = datetime.now(UTC)
            await session.flush()
            return view(row)

    async def delete(self, principal: AuthenticatedCreator, item: UUID) -> None:
        async with self.sessions.begin() as session:
            await self.authorize(session, principal)
            await session.delete(await self.owned(session, principal, item))

    async def idea(
        self,
        principal: AuthenticatedCreator,
        item: UUID,
        version: int,
        language: Literal["ru", "en"],
        writer: IdeaWriter,
    ) -> dict[str, object]:
        async with self.sessions.begin() as session:
            await self.authorize(session, principal)
            row = await self.owned(session, principal, item)
            if row.version != version:
                raise StudioConflict("stale_trend")
            note = creative_note(LibraryNote.model_validate(view_note(row)), language)
        # Studio retains its own account/session fences. Only authored text crosses this port.
        return await writer.save(note, language)


def view_note(row: SavedTrend) -> dict[str, Any]:
    return {key: getattr(row, key) for key in LibraryNote.model_fields}
