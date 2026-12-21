from datetime import UTC, datetime, timedelta
from decimal import Decimal
from os import environ
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete

from app.analytics.performance_evidence import (
    ContentPerformanceEvidence,
    CreatorPerformanceEvidence,
)
from app.content.models import ContentItem, ContentKind, MetricSnapshot
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.performance_evidence import (
    SqlAlchemyContentPerformanceEvidenceRepository,
)
from app.social.models import ProviderPayload, ProviderResourceType, SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_performance_evidence_is_creator_scoped_and_preserves_decimal_history() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 8, tzinfo=UTC)
    creator_id, other_creator_id = uuid4(), uuid4()
    account_id, other_account_id = uuid4(), uuid4()
    content_id, empty_content_id, aggregate_content_id, other_content_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    payload_id, aggregate_payload_id, other_payload_id = uuid4(), uuid4(), uuid4()
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Evidence creator"),
                Creator(id=other_creator_id, display_name="Other evidence creator"),
            ]
        )
        session.add_all(
            [
                SocialAccount(
                    id=account_id,
                    creator_id=creator_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=f"evidence-{uuid4()}",
                    handle="evidence",
                    raw_payload={},
                    fetched_at=now,
                ),
                SocialAccount(
                    id=other_account_id,
                    creator_id=other_creator_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=f"other-evidence-{uuid4()}",
                    handle="other",
                    raw_payload={},
                    fetched_at=now,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                content(content_id, account_id, now),
                content(empty_content_id, account_id, now),
                content(aggregate_content_id, account_id, now),
                content(other_content_id, other_account_id, now),
            ]
        )
        await session.flush()
        session.add(
            ProviderPayload(
                id=payload_id,
                platform=SocialPlatform.INSTAGRAM,
                resource_type=ProviderResourceType.METRICS,
                external_id=f"evidence-payload-{uuid4()}",
                social_account_id=account_id,
                content_item_id=content_id,
                payload_sha256="b" * 64,
                payload={},
                fetched_at=now,
            )
        )
        session.add(
            ProviderPayload(
                id=other_payload_id,
                platform=SocialPlatform.INSTAGRAM,
                resource_type=ProviderResourceType.METRICS,
                external_id=f"other-evidence-payload-{uuid4()}",
                social_account_id=other_account_id,
                content_item_id=other_content_id,
                payload_sha256="d" * 64,
                payload={},
                fetched_at=now,
            )
        )
        session.add(
            ProviderPayload(
                id=aggregate_payload_id,
                platform=SocialPlatform.INSTAGRAM,
                resource_type=ProviderResourceType.METRICS,
                external_id=f"aggregate-evidence-payload-{uuid4()}",
                social_account_id=account_id,
                content_item_id=aggregate_content_id,
                payload_sha256="c" * 64,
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
                    metric_value=Decimal("10.125"),
                    observed_at=now - timedelta(hours=1),
                    fetched_at=now,
                ),
                MetricSnapshot(
                    content_item_id=other_content_id,
                    provider_payload_id=other_payload_id,
                    metric_name="views",
                    metric_value=Decimal("999"),
                    observed_at=now + timedelta(days=1),
                    fetched_at=now,
                ),
                MetricSnapshot(
                    content_item_id=aggregate_content_id,
                    provider_payload_id=aggregate_payload_id,
                    metric_name="views",
                    metric_value=Decimal("15.875"),
                    observed_at=now + timedelta(hours=1),
                    fetched_at=now,
                ),
                MetricSnapshot(
                    content_item_id=content_id,
                    provider_payload_id=payload_id,
                    metric_name="views",
                    metric_value=Decimal("12.875"),
                    observed_at=now,
                    fetched_at=now,
                ),
                MetricSnapshot(
                    content_item_id=content_id,
                    provider_payload_id=payload_id,
                    metric_name="reach",
                    metric_value=Decimal("8"),
                    observed_at=now,
                    fetched_at=now,
                ),
            ]
        )
        await session.commit()

    try:
        service = ContentPerformanceEvidence(SqlAlchemyContentPerformanceEvidenceRepository())
        creator_service = CreatorPerformanceEvidence(
            SqlAlchemyContentPerformanceEvidenceRepository()
        )
        evidence = await service.execute(creator_id, content_id)
        empty_evidence = await service.execute(creator_id, empty_content_id)
        assert [item.metric_name for item in evidence] == ["reach", "views"]
        assert evidence[1].first_value == Decimal("10.125")
        assert evidence[1].latest_value == Decimal("12.875")
        assert evidence[1].absolute_change == Decimal("2.750")
        assert evidence[1].signed_change == Decimal("2.750")
        assert evidence[1].observation_count == 2
        assert empty_evidence == ()

        creator_evidence = await creator_service.execute(creator_id)
        assert [item.metric_name for item in creator_evidence] == ["reach", "views"]
        views = creator_evidence[1]
        assert views.minimum_value == Decimal("12.875")
        assert views.median_value == Decimal("14.375")
        assert views.maximum_value == Decimal("15.875")
        assert not hasattr(views, "absolute_change")
        assert views.contributing_content_count == 2
        assert views.observation_count == 3

        repository = SqlAlchemyContentPerformanceEvidenceRepository()
        assert await repository.metric_history(other_creator_id, content_id) is None
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, other_creator_id]))
            )
            await session.execute(
                delete(ProviderPayload).where(
                    ProviderPayload.id.in_([payload_id, aggregate_payload_id, other_payload_id])
                )
            )
            await session.commit()
        await engine.dispose()


def content(content_id: UUID, social_account_id: UUID, now: datetime) -> ContentItem:
    return ContentItem(
        id=content_id,
        social_account_id=social_account_id,
        platform=SocialPlatform.INSTAGRAM,
        external_content_id=f"evidence-content-{uuid4()}",
        kind=ContentKind.SHORT_VIDEO,
        caption=None,
        permalink=None,
        published_at=now,
        duration_seconds=None,
        raw_payload={},
        fetched_at=now,
    )
