from datetime import UTC, datetime, timedelta
from decimal import Decimal
from os import environ
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete

from app.analytics.performance_evidence import ContentPerformanceEvidence
from app.content.models import ContentItem, ContentKind, MetricSnapshot
from app.creators.models import Creator, CreatorProfileBaseline
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.content_briefs import SqlAlchemyContentBriefReadRepository
from app.infrastructure.persistence.performance_evidence import (
    SqlAlchemyContentPerformanceEvidenceRepository,
)
from app.planning.content_brief_outcome_evidence import (
    ContentBriefOutcomeNotFoundError,
    GetContentBriefOutcomeEvidence,
)
from app.planning.models import ContentBrief, ContentBriefStatus
from app.social.models import ProviderPayload, ProviderResourceType, SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_published_content_brief_outcome_is_owned_and_uses_canonical_snapshots() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 9, tzinfo=UTC)
    creator_id, other_creator_id = uuid4(), uuid4()
    account_id, other_account_id = uuid4(), uuid4()
    content_item_id, other_content_item_id = uuid4(), uuid4()
    baseline_id, content_brief_id = uuid4(), uuid4()
    payload_id = uuid4()
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Outcome creator"),
                Creator(id=other_creator_id, display_name="Other outcome creator"),
            ]
        )
        session.add_all(
            [
                SocialAccount(
                    id=account_id,
                    creator_id=creator_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=f"outcome-{uuid4()}",
                    raw_payload={},
                    fetched_at=now,
                ),
                SocialAccount(
                    id=other_account_id,
                    creator_id=other_creator_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=f"other-outcome-{uuid4()}",
                    raw_payload={},
                    fetched_at=now,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                content(content_item_id, account_id, now),
                content(other_content_item_id, other_account_id, now),
                CreatorProfileBaseline(
                    id=baseline_id,
                    creator_id=creator_id,
                    version=1,
                    schema_version="2",
                    evidence={"schema_version": "2", "metrics": []},
                ),
            ]
        )
        await session.flush()
        session.add(
            ProviderPayload(
                id=payload_id,
                platform=SocialPlatform.INSTAGRAM,
                resource_type=ProviderResourceType.METRICS,
                external_id=f"outcome-payload-{uuid4()}",
                social_account_id=account_id,
                content_item_id=content_item_id,
                payload_sha256="e" * 64,
                payload={},
                fetched_at=now,
            )
        )
        session.add(
            ContentBrief(
                id=content_brief_id,
                creator_id=creator_id,
                source_creator_profile_baseline_id=baseline_id,
                published_content_item_id=content_item_id,
                status=ContentBriefStatus.PUBLISHED.value,
                objective="Outcome objective",
                concept="Outcome concept",
                hook="Outcome hook",
                intended_content_format="short_video",
            )
        )
        await session.flush()
        session.add_all(
            [
                MetricSnapshot(
                    content_item_id=content_item_id,
                    provider_payload_id=payload_id,
                    metric_name="views",
                    metric_value=Decimal("12.500"),
                    observed_at=now - timedelta(hours=1),
                    fetched_at=now,
                ),
                MetricSnapshot(
                    content_item_id=content_item_id,
                    provider_payload_id=payload_id,
                    metric_name="views",
                    metric_value=Decimal("10.250"),
                    observed_at=now,
                    fetched_at=now,
                ),
            ]
        )
        await session.commit()

    try:
        service = GetContentBriefOutcomeEvidence(
            SqlAlchemyContentBriefReadRepository(),
            ContentPerformanceEvidence(SqlAlchemyContentPerformanceEvidenceRepository()),
        )
        outcome = await service.execute(creator_id, content_brief_id)

        assert outcome.content_brief_id == content_brief_id
        assert outcome.published_content_item_id == content_item_id
        assert outcome.metrics[0].metric_name == "views"
        assert outcome.metrics[0].first_value == Decimal("12.500")
        assert outcome.metrics[0].latest_value == Decimal("10.250")
        assert outcome.metrics[0].absolute_change == Decimal("2.250")
        with pytest.raises(ContentBriefOutcomeNotFoundError):
            await service.execute(other_creator_id, content_brief_id)
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(ContentBrief).where(ContentBrief.id == content_brief_id))
            await session.execute(
                delete(ContentItem).where(
                    ContentItem.id.in_([content_item_id, other_content_item_id])
                )
            )
            await session.execute(delete(ProviderPayload).where(ProviderPayload.id == payload_id))
            await session.execute(
                delete(SocialAccount).where(SocialAccount.id.in_([account_id, other_account_id]))
            )
            await session.execute(
                delete(CreatorProfileBaseline).where(CreatorProfileBaseline.id == baseline_id)
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, other_creator_id]))
            )
            await session.commit()
        await engine.dispose()


def content(content_item_id: UUID, account_id: UUID, now: datetime) -> ContentItem:
    return ContentItem(
        id=content_item_id,
        social_account_id=account_id,
        platform=SocialPlatform.INSTAGRAM,
        external_content_id=f"outcome-content-{uuid4()}",
        kind=ContentKind.SHORT_VIDEO,
        raw_payload={},
        fetched_at=now,
    )
