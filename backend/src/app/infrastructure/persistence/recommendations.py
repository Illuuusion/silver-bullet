"""PostgreSQL adapter: immutable goals and recommendations, independently fenced sources."""

import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Integer, UniqueConstraint, func, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from app.content.media_analysis_artifacts import MediaAnalysisSourceChangedError
from app.content.models import ContentItem, ContentKind, ContentMediaAsset, ContentMediaKind
from app.creators.models import Creator
from app.identity.contracts import AuthenticatedCreator
from app.identity.models import User, UserSession
from app.infrastructure.database import Base, SessionLocal
from app.infrastructure.persistence.media_source_fence import lock_current_media
from app.recommendations.application import validate_output
from app.recommendations.contracts import (
    AuthorizationSnapshot,
    Binding,
    Conflict,
    EvidenceStale,
    Forbidden,
    Generate,
    GeneratedIdea,
    GenerationRequest,
    Goals,
    GoalVersion,
    InvalidOutput,
    NotFound,
    Recommendation,
    Source,
    SourceIneligible,
    SourceStale,
    Unauthorized,
)
from app.recommendations.rendering import render_idea
from app.social.models import SocialAccount


class GoalRow(Base):
    __tablename__ = "creator_goal_versions"
    __table_args__ = (UniqueConstraint("creator_id", "version"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    goals: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RecommendationRow(Base):
    __tablename__ = "reel_recommendations"
    __table_args__ = (UniqueConstraint("creator_id", "idempotency_key"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"))
    idempotency_key: Mapped[UUID] = mapped_column()
    command: Mapped[dict[str, object]] = mapped_column(JSONB)
    payload: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


def goal_view(row: GoalRow) -> GoalVersion:
    return GoalVersion(
        id=row.id,
        version=row.version,
        goals=Goals.model_validate(row.goals),
        created_at=row.created_at,
    )


class RecommendationRepository:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession] = SessionLocal,
        authorization: AuthorizationSnapshot | None = None,
    ) -> None:
        # None is the explicit offline/operator seam; HTTP always binds a principal.
        self.sessions = sessions
        self.authorization = authorization
        self.account_binding: tuple[UUID, str, str] | None = None

    def for_principal(self, principal: AuthenticatedCreator) -> "RecommendationRepository":
        return RecommendationRepository(
            self.sessions,
            AuthorizationSnapshot(
                user_id=principal.principal.user.id,
                session_id=principal.principal.session.id,
                creator_id=principal.creator.id,
                authenticated_at=principal.principal.session.authenticated_at,
                expires_at=principal.principal.session.expires_at,
                user_updated_at=principal.principal.user.updated_at,
                credential_fingerprint=sha256(
                    (
                        principal.principal.session.secret_digest
                        + principal.principal.session.csrf_secret_digest
                    ).encode()
                ).hexdigest(),
            ),
        )

    @asynccontextmanager
    async def _transaction(self) -> AsyncGenerator[AsyncSession]:
        try:
            async with self.sessions.begin() as session:
                await session.execute(text("SET LOCAL lock_timeout = '5s'"))
                await session.execute(text("SET LOCAL statement_timeout = '10s'"))
                yield session
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) in {"40P01", "40001", "55P03", "57014"}:
                raise Conflict("Concurrent database change") from None
            raise

    async def _authorize(self, session: AsyncSession, creator: UUID) -> None:
        auth = self.authorization
        if auth is None:
            return
        # User -> Session -> Creator: locks live only in this short transaction.
        user = await session.scalar(select(User).where(User.id == auth.user_id).with_for_update())
        credential = await session.scalar(
            select(UserSession).where(UserSession.id == auth.session_id).with_for_update()
        )
        now = await session.scalar(select(func.clock_timestamp()))
        if (
            user is None
            or user.status != "active"
            or user.updated_at != auth.user_updated_at
            or credential is None
            or credential.user_id != auth.user_id
            or credential.revoked_at is not None
            or now is None
            or sha256(
                (credential.secret_digest + credential.csrf_secret_digest).encode()
            ).hexdigest()
            != auth.credential_fingerprint
            or credential.expires_at <= now
            or credential.authenticated_at > now
            or credential.authenticated_at != auth.authenticated_at
            or credential.expires_at != auth.expires_at
        ):
            raise Unauthorized()
        owner = await session.scalar(select(Creator).where(Creator.id == creator).with_for_update())
        if creator != auth.creator_id or owner is None or owner.owner_user_id != auth.user_id:
            raise Forbidden()

    async def _account(self, session: AsyncSession, creator: UUID, account: UUID) -> None:
        row = await session.scalar(
            select(SocialAccount).where(SocialAccount.id == account).with_for_update()
        )
        if row is None or row.creator_id != creator:
            if self.authorization is not None and self.account_binding is not None:
                raise Forbidden()
            raise NotFound()
        binding = (row.id, row.platform.value, row.external_account_id)
        if self.account_binding is not None and binding != self.account_binding:
            raise Conflict("Account binding changed")
        self.account_binding = binding

    async def goals(self, creator: UUID) -> GoalVersion | None:
        async with self._transaction() as session:
            await self._authorize(session, creator)
            row = await session.scalar(
                select(GoalRow)
                .where(GoalRow.creator_id == creator)
                .order_by(GoalRow.version.desc())
                .limit(1)
            )
            return goal_view(row) if row else None

    async def save_goals(self, creator: UUID, goals: Goals) -> GoalVersion:
        async with self._transaction() as session:
            await self._authorize(session, creator)
            if (
                await session.scalar(
                    select(Creator.id).where(Creator.id == creator).with_for_update()
                )
                is None
            ):
                raise NotFound()
            previous = await session.scalar(
                select(func.max(GoalRow.version)).where(GoalRow.creator_id == creator)
            )
            row = GoalRow(
                creator_id=creator, version=(previous or 0) + 1, goals=goals.model_dump(mode="json")
            )
            session.add(row)
            await session.flush()
            return goal_view(row)

    async def _source(
        self, session: AsyncSession, creator: UUID, content: UUID, account: UUID
    ) -> Source:
        item = await session.scalar(
            select(ContentItem)
            .join(SocialAccount, ContentItem.social_account_id == SocialAccount.id)
            .where(
                ContentItem.id == content,
                ContentItem.social_account_id == account,
                ContentItem.kind == ContentKind.SHORT_VIDEO,
                SocialAccount.creator_id == creator,
            )
        )
        if item is None:
            raise NotFound()
        asset = await session.scalar(
            select(ContentMediaAsset)
            .where(
                ContentMediaAsset.content_item_id == item.id,
                ContentMediaAsset.media_kind == ContentMediaKind.VIDEO,
            )
            .order_by(ContentMediaAsset.created_at.desc(), ContentMediaAsset.id.desc())
            .limit(1)
        )
        if asset is None or not item.caption or not item.caption.strip():
            raise SourceIneligible("No usable caption or current video source")
        account_row = await session.get(SocialAccount, account)
        if account_row is None:
            raise NotFound()
        identity = [
            account_row.external_account_id,
            account_row.platform.value,
            str(item.id),
            str(account),
            item.external_content_id,
            item.caption,
            item.fetched_at.isoformat(),
            str(asset.id),
            asset.source_revision,
            asset.sha256,
            asset.source_url,
        ]
        return Source(
            binding=Binding(
                content_id=item.id,
                account_id=account,
                external_content_id=item.external_content_id,
                asset_id=asset.id,
                source_revision=asset.source_revision,
                media_sha256=asset.sha256,
                fingerprint=sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest(),
            ),
            caption=item.caption[:2000],
            caption_truncated=len(item.caption) > 2000,
            observed_at=item.fetched_at,
            published_at=item.published_at,
        )

    async def select(
        self, creator: UUID, command: Generate
    ) -> tuple[GoalVersion, GenerationRequest]:
        async with self._transaction() as session:
            await self._authorize(session, creator)
            await self._account(session, creator, command.account_id)
            row = await session.scalar(
                select(GoalRow).where(
                    GoalRow.id == command.goal_version_id, GoalRow.creator_id == creator
                )
            )
            if (
                row is None
                or await session.scalar(
                    select(SocialAccount.id).where(
                        SocialAccount.id == command.account_id, SocialAccount.creator_id == creator
                    )
                )
                is None
            ):
                raise NotFound()
            ids = (
                await session.scalars(
                    select(ContentItem.id)
                    .where(
                        ContentItem.social_account_id == command.account_id,
                        ContentItem.kind == ContentKind.SHORT_VIDEO,
                        ContentItem.caption.is_not(None),
                        ContentItem.caption != "",
                    )
                    .order_by(ContentItem.published_at.desc().nulls_last(), ContentItem.id.desc())
                    .limit(20)
                )
            ).all()
            sources: list[Source] = []
            for identifier in ids:
                try:
                    sources.append(
                        await self._source(session, creator, identifier, command.account_id)
                    )
                except Conflict:
                    continue
                if len(sources) == 5:
                    break
            if not sources:
                raise Conflict("Import Reels with captions and video references first")
            goals = goal_view(row)
            ru = goals.goals.language == "ru"
            limitations = (
                "Качество AI-персонализации не проверено; требуется проверка автором."
                if ru
                else "AI personalization quality is untested; creator review is required.",
                "Использованы только подписи; речь, изображение и модельные наблюдения неизвестны."
                if ru
                else "Captions only; speech, visuals and model observations are unknown.",
                "Метрики не выбраны; выводы о результативности недоступны."
                if ru
                else "Metrics are not selected; performance conclusions are unavailable.",
                "До пяти недавних Reels из ограниченного окна; подписи могут быть сокращены."
                if ru
                else "Up to five recent Reels from a bounded window; captions may be truncated.",
            )
            return goals, GenerationRequest(
                goals=goals.goals, sources=tuple(sources), limitations=limitations
            )

    async def _project(
        self, session: AsyncSession, creator: UUID, row: RecommendationRow
    ) -> Recommendation:
        result = Recommendation.model_validate(row.payload)
        if any(source.metrics for source in result.request.sources):
            raise NotFound()
        try:
            validate_output(result.request, result.idea)
        except InvalidOutput:
            # No immutable history rewrite. Old unconstrained prose is hidden on reads.
            result = result.model_copy(
                update={
                    "legacy_projection": True,
                    "idea": render_idea(result.request).model_copy(
                        update={"producer": result.idea.producer}
                    ),
                }
            )
        current = True
        for source in result.request.sources:
            try:
                fresh = await self._source(
                    session, creator, source.binding.content_id, source.binding.account_id
                )
                current = current and fresh == source
            except Conflict:
                current = False
        return result.model_copy(update={"current": current})

    async def existing(self, creator: UUID, command: Generate) -> Recommendation | None:
        async with self._transaction() as session:
            await self._authorize(session, creator)
            row = await session.scalar(
                select(RecommendationRow).where(
                    RecommendationRow.creator_id == creator,
                    RecommendationRow.idempotency_key == command.idempotency_key,
                )
            )
            if row is None:
                return None
            if row.command != command.model_dump(mode="json"):
                raise Conflict("Idempotency key reused with different parameters")
            return await self._project(session, creator, row)

    async def persist(
        self,
        creator: UUID,
        command: Generate,
        goals: GoalVersion,
        request: GenerationRequest,
        idea: GeneratedIdea,
    ) -> Recommendation:
        if any(source.metrics for source in request.sources):
            raise EvidenceStale("No trusted measurements selected")
        validate_output(request, idea)
        async with self._transaction() as session:
            await self._authorize(session, creator)
            if (
                await session.scalar(
                    select(Creator.id).where(Creator.id == creator).with_for_update()
                )
                is None
            ):
                raise NotFound()
            existing = await session.scalar(
                select(RecommendationRow).where(
                    RecommendationRow.creator_id == creator,
                    RecommendationRow.idempotency_key == command.idempotency_key,
                )
            )
            if existing:
                if existing.command != command.model_dump(mode="json"):
                    raise Conflict("Idempotency key reused")
                return await self._project(session, creator, existing)
            await self._account(session, creator, command.account_id)
            goal = await session.scalar(
                select(GoalRow).where(
                    GoalRow.id == command.goal_version_id, GoalRow.creator_id == creator
                )
            )
            if goal is None or goal_view(goal) != goals or request.goals != goals.goals:
                raise Conflict("Goals changed")
            for source in sorted(request.sources, key=lambda s: str(s.binding.content_id)):
                # Lock content as well as the canonical media slot before comparing exact evidence.
                locked_content = await session.scalar(
                    select(ContentItem.id)
                    .where(ContentItem.id == source.binding.content_id)
                    .with_for_update()
                )
                if locked_content is None:
                    raise SourceStale("Source removed")
                try:
                    await lock_current_media(
                        session,
                        source.binding.asset_id,
                        revision=source.binding.source_revision,
                        sha256=source.binding.media_sha256,
                    )
                except MediaAnalysisSourceChangedError:
                    raise SourceStale("Source replaced during generation") from None
                try:
                    fresh = await self._source(
                        session, creator, source.binding.content_id, command.account_id
                    )
                except NotFound:
                    raise SourceStale("Source ownership changed") from None
                if source.binding.account_id != command.account_id or fresh != source:
                    raise SourceStale("Source evidence changed")
            await self._authorize(session, creator)
            now = await session.scalar(select(func.clock_timestamp()))
            assert now is not None
            result = Recommendation(
                id=uuid4(),
                created_at=now,
                goal_version=goals,
                request=request,
                idea=idea,
                provider=idea.producer.provider,
                current=True,
            )
            session.add(
                RecommendationRow(
                    id=result.id,
                    creator_id=creator,
                    idempotency_key=command.idempotency_key,
                    command=command.model_dump(mode="json"),
                    payload=result.model_dump(mode="json"),
                )
            )
            await session.flush()
            return result

    async def get(self, creator: UUID, identifier: UUID) -> Recommendation:
        async with self._transaction() as session:
            await self._authorize(session, creator)
            row = await session.scalar(
                select(RecommendationRow).where(
                    RecommendationRow.id == identifier, RecommendationRow.creator_id == creator
                )
            )
            if row is None:
                raise NotFound()
            return await self._project(session, creator, row)

    async def list(self, creator: UUID) -> tuple[Recommendation, ...]:
        async with self._transaction() as session:
            await self._authorize(session, creator)
            rows = (
                await session.scalars(
                    select(RecommendationRow)
                    .where(RecommendationRow.creator_id == creator)
                    .order_by(RecommendationRow.created_at.desc(), RecommendationRow.id.desc())
                    .limit(20)
                )
            ).all()
            results: list[Recommendation] = []
            for row in rows:
                try:
                    results.append(await self._project(session, creator, row))
                except NotFound:
                    continue
            return tuple(results)
