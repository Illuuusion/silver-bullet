from datetime import UTC, datetime, timedelta
from decimal import Decimal
from os import environ
from uuid import uuid4

import pytest
from sqlalchemy import delete

from app.analytics.content_intelligence_context import GetContentIntelligenceContext
from app.content.models import (
    ContentFeatureBaseline,
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
    ContentTranscript,
    ContentVisualObservation,
    MetricSnapshot,
)
from app.creators.models import Creator, CreatorProfileBaseline
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.content_briefs import SqlAlchemyContentBriefReadRepository
from app.infrastructure.persistence.content_intelligence_context import (
    SqlAlchemyContentIntelligenceContextRepository,
)
from app.planning.content_brief_outcome_evidence import (
    ContentBriefOutcomeNotFoundError,
    ContentBriefOutcomeUnavailableError,
)
from app.planning.content_brief_outcome_intelligence_context import (
    GetContentBriefOutcomeIntelligenceContext,
)
from app.planning.models import ContentBrief, ContentBriefStatus
from app.social.models import ProviderPayload, ProviderResourceType, SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_published_brief_outcome_intelligence_context_is_owned_and_complete() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 11, tzinfo=UTC)
    creator_id, foreign_creator_id = uuid4(), uuid4()
    account_id, foreign_account_id = uuid4(), uuid4()
    content_id, empty_content_id, foreign_content_id = uuid4(), uuid4(), uuid4()
    baseline_id = uuid4()
    brief_id, empty_brief_id, draft_brief_id, inconsistent_brief_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    asset_id = uuid4()
    transcript_id, observation_id = uuid4(), uuid4()
    feature_id, payload_id, metric_id = uuid4(), uuid4(), uuid4()

    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Outcome intelligence"),
                Creator(id=foreign_creator_id, display_name="Foreign"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                SocialAccount(
                    id=account_id,
                    creator_id=creator_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=str(account_id),
                    raw_payload={},
                    fetched_at=now,
                ),
                SocialAccount(
                    id=foreign_account_id,
                    creator_id=foreign_creator_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=str(foreign_account_id),
                    raw_payload={},
                    fetched_at=now,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                ContentItem(
                    id=item_id,
                    social_account_id=owner_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=str(item_id),
                    kind=ContentKind.SHORT_VIDEO,
                    raw_payload={},
                    fetched_at=now,
                )
                for item_id, owner_id in (
                    (content_id, account_id),
                    (empty_content_id, account_id),
                    (foreign_content_id, foreign_account_id),
                )
            ]
        )
        session.add(
            CreatorProfileBaseline(
                id=baseline_id,
                creator_id=creator_id,
                version=1,
                schema_version="5",
                evidence={"schema_version": "5", "metrics": []},
            )
        )
        await session.flush()
        session.add_all(
            [
                ContentBrief(
                    id=brief_id,
                    creator_id=creator_id,
                    source_creator_profile_baseline_id=baseline_id,
                    published_content_item_id=content_id,
                    status=ContentBriefStatus.PUBLISHED.value,
                    objective="Published",
                    concept="Concept",
                    hook="Hook",
                    intended_content_format="short_video",
                ),
                ContentBrief(
                    id=empty_brief_id,
                    creator_id=creator_id,
                    source_creator_profile_baseline_id=baseline_id,
                    published_content_item_id=empty_content_id,
                    status=ContentBriefStatus.PUBLISHED.value,
                    objective="Empty",
                    concept="Concept",
                    hook="Hook",
                    intended_content_format="short_video",
                ),
                ContentBrief(
                    id=draft_brief_id,
                    creator_id=creator_id,
                    source_creator_profile_baseline_id=baseline_id,
                    status=ContentBriefStatus.DRAFT.value,
                    objective="Draft",
                    concept="Concept",
                    hook="Hook",
                    intended_content_format="short_video",
                ),
                ContentBrief(
                    id=inconsistent_brief_id,
                    creator_id=creator_id,
                    source_creator_profile_baseline_id=baseline_id,
                    status=ContentBriefStatus.PUBLISHED.value,
                    objective="Inconsistent legacy record",
                    concept="Concept",
                    hook="Hook",
                    intended_content_format="short_video",
                ),
            ]
        )
        session.add(
            ContentMediaAsset(
                id=asset_id,
                content_item_id=content_id,
                acquisition_state=ContentMediaAcquisitionState.STORED,
                storage_key=str(asset_id),
                media_kind=ContentMediaKind.VIDEO,
                content_type="video/mp4",
                byte_size=1,
                sha256="a" * 64,
                created_at=now,
            )
        )
        session.add_all(
            [
                ContentTranscript(
                    id=transcript_id,
                    media_asset_id=asset_id,
                    language="en",
                    text="Hi\nмир",
                    sha256="b" * 64,
                    created_at=now,
                ),
                ContentVisualObservation(
                    id=observation_id,
                    media_asset_id=asset_id,
                    observed_at_ms=10,
                    observation_kind="scene",
                    observation="narrative must not leave persistence",
                    sha256="c" * 64,
                    created_at=now,
                ),
                ContentFeatureBaseline(
                    id=feature_id,
                    content_item_id=content_id,
                    version=1,
                    schema_version="1",
                    features={
                        "schema_version": "1",
                        "caption_present": True,
                        "caption_length": 2,
                        "hashtag_count": 0,
                        "mention_count": 0,
                        "duration_seconds": None,
                        "published_at_present": True,
                    },
                    created_at=now,
                ),
            ]
        )
        session.add(
            ProviderPayload(
                id=payload_id,
                platform=SocialPlatform.INSTAGRAM,
                resource_type=ProviderResourceType.METRICS,
                external_id=str(payload_id),
                social_account_id=account_id,
                content_item_id=content_id,
                payload_sha256="d" * 64,
                payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        session.add(
            MetricSnapshot(
                id=metric_id,
                content_item_id=content_id,
                provider_payload_id=payload_id,
                metric_name="views",
                metric_value=Decimal("12"),
                observed_at=now - timedelta(hours=1),
                fetched_at=now,
            )
        )
        await session.commit()

    try:
        service = GetContentBriefOutcomeIntelligenceContext(
            SqlAlchemyContentBriefReadRepository(),
            GetContentIntelligenceContext(SqlAlchemyContentIntelligenceContextRepository()),
        )
        outcome = await service.execute(creator_id, brief_id)

        assert outcome.content_brief_id == brief_id
        assert outcome.published_content_item_id == content_id
        assert outcome.context.metrics[0].latest_value == Decimal("12")
        assert outcome.context.latest_feature_baseline is not None
        assert outcome.context.latest_feature_baseline.id == feature_id
        assert outcome.context.transcript_evidence.character_count_total == 6
        assert outcome.context.visual_observation_evidence.observation_kind_counts == {"scene": 1}
        assert "narrative must not leave persistence" not in str(outcome)
        empty = await service.execute(creator_id, empty_brief_id)
        assert empty.context.metrics == ()
        assert empty.context.latest_feature_baseline is None
        assert empty.context.transcript_evidence.included_transcript_count == 0
        assert empty.context.visual_observation_evidence.included_observation_count == 0
        with pytest.raises(ContentBriefOutcomeNotFoundError):
            await service.execute(foreign_creator_id, brief_id)
        with pytest.raises(ContentBriefOutcomeUnavailableError):
            await service.execute(creator_id, draft_brief_id)
        with pytest.raises(ContentBriefOutcomeNotFoundError):
            await service.execute(creator_id, inconsistent_brief_id)
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentVisualObservation).where(
                    ContentVisualObservation.id == observation_id
                )
            )
            await session.execute(
                delete(ContentTranscript).where(ContentTranscript.id == transcript_id)
            )
            await session.execute(
                delete(ContentFeatureBaseline).where(ContentFeatureBaseline.id == feature_id)
            )
            await session.execute(delete(ContentMediaAsset).where(ContentMediaAsset.id == asset_id))
            await session.execute(
                delete(ContentBrief).where(
                    ContentBrief.id.in_(
                        [brief_id, empty_brief_id, draft_brief_id, inconsistent_brief_id]
                    )
                )
            )
            await session.execute(
                delete(CreatorProfileBaseline).where(CreatorProfileBaseline.id == baseline_id)
            )
            await session.execute(
                delete(ContentItem).where(
                    ContentItem.id.in_([content_id, empty_content_id, foreign_content_id])
                )
            )
            await session.execute(delete(ProviderPayload).where(ProviderPayload.id == payload_id))
            await session.execute(
                delete(SocialAccount).where(SocialAccount.id.in_([account_id, foreign_account_id]))
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, foreign_creator_id]))
            )
            await session.commit()
        await engine.dispose()
