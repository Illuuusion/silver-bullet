from datetime import UTC, datetime, timedelta
from decimal import Decimal
from os import environ
from uuid import uuid4

import pytest
from sqlalchemy import delete

from app.content.models import ContentItem, ContentKind, MetricSnapshot
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.canonical_reads import SqlAlchemyCanonicalReadRepository
from app.social.models import ProviderPayload, ProviderResourceType, SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_canonical_reads_enforce_creator_scope_and_stable_content_metric_ordering() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 7, tzinfo=UTC)
    creator_id, other_creator_id, account_id = uuid4(), uuid4(), uuid4()
    content_id, older_content_id, payload_id = uuid4(), uuid4(), uuid4()
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Read integration creator"),
                Creator(id=other_creator_id, display_name="Other creator"),
            ]
        )
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=f"account-{uuid4()}",
                handle="creator",
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        session.add_all(
            [
                ContentItem(
                    id=content_id,
                    social_account_id=account_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=f"reel-{uuid4()}",
                    kind=ContentKind.SHORT_VIDEO,
                    caption="Newest",
                    permalink=None,
                    published_at=now,
                    duration_seconds=None,
                    raw_payload={},
                    fetched_at=now,
                ),
                ContentItem(
                    id=older_content_id,
                    social_account_id=account_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=f"reel-{uuid4()}",
                    kind=ContentKind.SHORT_VIDEO,
                    caption="Older",
                    permalink=None,
                    published_at=now - timedelta(days=1),
                    duration_seconds=None,
                    raw_payload={},
                    fetched_at=now,
                ),
            ]
        )
        await session.flush()
        session.add(
            ProviderPayload(
                id=payload_id,
                platform=SocialPlatform.INSTAGRAM,
                resource_type=ProviderResourceType.METRICS,
                external_id=f"payload-{uuid4()}",
                social_account_id=account_id,
                content_item_id=content_id,
                payload_sha256="a" * 64,
                payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        session.add_all(
            [
                MetricSnapshot(
                    content_item_id=content_id,
                    provider_payload_id=payload_id,
                    metric_name="views",
                    metric_value=Decimal("120"),
                    observed_at=now,
                    fetched_at=now,
                ),
                MetricSnapshot(
                    content_item_id=content_id,
                    provider_payload_id=payload_id,
                    metric_name="views",
                    metric_value=Decimal("100"),
                    observed_at=now - timedelta(hours=1),
                    fetched_at=now,
                ),
                MetricSnapshot(
                    content_item_id=content_id,
                    provider_payload_id=payload_id,
                    metric_name="reach",
                    metric_value=Decimal("80"),
                    observed_at=now,
                    fetched_at=now,
                ),
            ]
        )
        await session.commit()
    try:
        repository = SqlAlchemyCanonicalReadRepository()
        accounts = await repository.list_social_accounts(creator_id)
        foreign_accounts = await repository.list_social_accounts(other_creator_id)
        first_page = await repository.list_content(creator_id, account_id, 1, 0)
        second_page = await repository.list_content(creator_id, account_id, 1, 1)
        foreign_content = await repository.list_content(other_creator_id, account_id, 25, 0)
        history = await repository.list_metrics(creator_id, content_id, "views")
        foreign_history = await repository.list_metrics(other_creator_id, content_id, None)

        assert [account.id for account in accounts] == [account_id]
        assert foreign_accounts == ()
        assert [item.id for item in first_page] == [content_id]
        assert [item.id for item in second_page] == [older_content_id]
        assert foreign_content == ()
        assert [snapshot.metric_value for snapshot in history] == [Decimal("120"), Decimal("100")]
        assert foreign_history == ()
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, other_creator_id]))
            )
            await session.execute(delete(ProviderPayload).where(ProviderPayload.id == payload_id))
            await session.commit()
        await engine.dispose()
