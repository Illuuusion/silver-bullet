from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.models import ContentItem, MetricSnapshot
from app.infrastructure.database import SessionLocal
from app.social.application.read_dtos import ReadContentItem, ReadMetricSnapshot, ReadSocialAccount
from app.social.models import SocialAccount


class SqlAlchemyCanonicalReadRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def list_social_accounts(self, creator_id: UUID) -> tuple[ReadSocialAccount, ...]:
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(SocialAccount)
                    .where(SocialAccount.creator_id == creator_id)
                    .order_by(SocialAccount.created_at, SocialAccount.id)
                )
            ).all()
        return tuple(
            ReadSocialAccount(
                id=x.id,
                provider=x.platform.value,
                provider_account_id=x.external_account_id,
                handle=x.handle,
                display_name=x.display_name,
                account_type=x.account_type,
                created_at=x.created_at,
                updated_at=x.updated_at,
            )
            for x in rows
        )

    async def list_content(
        self, creator_id: UUID, account_id: UUID, limit: int, offset: int
    ) -> tuple[ReadContentItem, ...]:
        statement = (
            select(ContentItem)
            .join(SocialAccount)
            .where(SocialAccount.id == account_id, SocialAccount.creator_id == creator_id)
            .order_by(ContentItem.published_at.desc().nullslast(), ContentItem.id)
            .limit(limit)
            .offset(offset)
        )
        async with self._session_factory() as session:
            rows = (await session.scalars(statement)).all()
        return tuple(
            ReadContentItem(
                id=x.id,
                provider_content_id=x.external_content_id,
                kind=x.kind.value,
                caption=x.caption,
                permalink=x.permalink,
                published_at=x.published_at,
                duration_seconds=x.duration_seconds,
                created_at=x.created_at,
                updated_at=x.updated_at,
            )
            for x in rows
        )

    async def list_metrics(
        self, creator_id: UUID, content_id: UUID, metric_name: str | None
    ) -> tuple[ReadMetricSnapshot, ...]:
        statement = (
            select(MetricSnapshot)
            .join(ContentItem)
            .join(SocialAccount)
            .where(ContentItem.id == content_id, SocialAccount.creator_id == creator_id)
            .order_by(MetricSnapshot.observed_at.desc(), MetricSnapshot.metric_name)
        )
        if metric_name is not None:
            statement = statement.where(MetricSnapshot.metric_name == metric_name)
        async with self._session_factory() as session:
            rows = (await session.scalars(statement)).all()
        return tuple(
            ReadMetricSnapshot(
                metric_name=x.metric_name, metric_value=x.metric_value, observed_at=x.observed_at
            )
            for x in rows
        )
