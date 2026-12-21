from datetime import UTC, datetime, timedelta
from decimal import Decimal
from os import environ
from uuid import uuid4

import pytest
from sqlalchemy import delete

from app.analytics.content_intelligence_context import (
    ContentIntelligenceContextNotFoundError,
    GetContentIntelligenceContext,
)
from app.analytics.performance_evidence import ContentPerformanceEvidence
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
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.content_intelligence_context import (
    SqlAlchemyContentIntelligenceContextRepository,
)
from app.infrastructure.persistence.performance_evidence import (
    SqlAlchemyContentPerformanceEvidenceRepository,
)
from app.social.models import ProviderPayload, ProviderResourceType, SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_content_intelligence_context_is_owned_safe_and_deterministic() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 11, tzinfo=UTC)
    creator_id, foreign_creator_id = uuid4(), uuid4()
    account_id, foreign_account_id = uuid4(), uuid4()
    content_id, empty_content_id, foreign_content_id = uuid4(), uuid4(), uuid4()
    asset_ids = [uuid4(), uuid4()]
    foreign_asset_id = uuid4()
    transcript_ids = [uuid4(), uuid4()]
    observation_ids = [uuid4(), uuid4(), uuid4()]
    foreign_observation_id = uuid4()
    baseline_ids = [uuid4(), uuid4()]
    payload_ids = [uuid4(), uuid4()]
    metric_ids = [uuid4(), uuid4(), uuid4(), uuid4()]

    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Context"),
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
        await session.flush()
        session.add_all(
            [
                ContentMediaAsset(
                    id=asset_id,
                    content_item_id=content_id,
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key=str(asset_id),
                    media_kind=ContentMediaKind.VIDEO,
                    content_type="video/mp4",
                    byte_size=1,
                    sha256=f"{index + 1:064x}",
                    created_at=now,
                )
                for index, asset_id in enumerate(asset_ids)
            ]
            + [
                ContentMediaAsset(
                    id=foreign_asset_id,
                    content_item_id=foreign_content_id,
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key=str(foreign_asset_id),
                    media_kind=ContentMediaKind.VIDEO,
                    content_type="video/mp4",
                    byte_size=1,
                    sha256="f" * 64,
                    created_at=now,
                )
            ]
        )
        session.add_all(
            [
                ContentTranscript(
                    id=transcript_ids[0],
                    media_asset_id=asset_ids[0],
                    language="en",
                    text="Hi\nмир  \t!",
                    sha256="a" * 64,
                    created_at=now,
                ),
                ContentTranscript(
                    id=transcript_ids[1],
                    media_asset_id=asset_ids[1],
                    language="en",
                    text="one",
                    sha256="b" * 64,
                    created_at=now,
                ),
            ]
        )
        session.add_all(
            [
                ContentVisualObservation(
                    id=observation_id,
                    media_asset_id=asset_ids[index % 2],
                    observed_at_ms=index,
                    observation_kind=("scene" if index != 1 else "cut"),
                    observation="owned narrative",
                    sha256=f"{index + 10:064x}",
                    created_at=now,
                )
                for index, observation_id in enumerate(observation_ids)
            ]
            + [
                ContentVisualObservation(
                    id=foreign_observation_id,
                    media_asset_id=foreign_asset_id,
                    observed_at_ms=0,
                    observation_kind="foreign",
                    observation="foreign narrative",
                    sha256="e" * 64,
                    created_at=now,
                )
            ]
        )
        session.add_all(
            [
                ContentFeatureBaseline(
                    id=baseline_ids[0],
                    content_item_id=content_id,
                    version=1,
                    schema_version="1",
                    features=_features(3),
                    created_at=now - timedelta(seconds=1),
                ),
                ContentFeatureBaseline(
                    id=baseline_ids[1],
                    content_item_id=content_id,
                    version=2,
                    schema_version="1",
                    features=_features(9),
                    created_at=now,
                ),
            ]
        )
        session.add_all(
            [
                ProviderPayload(
                    id=payload_ids[0],
                    platform=SocialPlatform.INSTAGRAM,
                    resource_type=ProviderResourceType.METRICS,
                    external_id=str(payload_ids[0]),
                    social_account_id=account_id,
                    content_item_id=content_id,
                    payload_sha256="c" * 64,
                    payload={},
                    fetched_at=now,
                ),
                ProviderPayload(
                    id=payload_ids[1],
                    platform=SocialPlatform.INSTAGRAM,
                    resource_type=ProviderResourceType.METRICS,
                    external_id=str(payload_ids[1]),
                    social_account_id=foreign_account_id,
                    content_item_id=foreign_content_id,
                    payload_sha256="d" * 64,
                    payload={},
                    fetched_at=now,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                MetricSnapshot(
                    id=metric_ids[0],
                    content_item_id=content_id,
                    provider_payload_id=payload_ids[0],
                    metric_name="views",
                    metric_value=Decimal("10"),
                    observed_at=now - timedelta(hours=1),
                    fetched_at=now,
                ),
                MetricSnapshot(
                    id=metric_ids[1],
                    content_item_id=content_id,
                    provider_payload_id=payload_ids[0],
                    metric_name="views",
                    metric_value=Decimal("13"),
                    observed_at=now,
                    fetched_at=now,
                ),
                MetricSnapshot(
                    id=metric_ids[2],
                    content_item_id=content_id,
                    provider_payload_id=payload_ids[0],
                    metric_name="reach",
                    metric_value=Decimal("7"),
                    observed_at=now,
                    fetched_at=now,
                ),
                MetricSnapshot(
                    id=metric_ids[3],
                    content_item_id=foreign_content_id,
                    provider_payload_id=payload_ids[1],
                    metric_name="views",
                    metric_value=Decimal("999"),
                    observed_at=now,
                    fetched_at=now,
                ),
            ]
        )
        await session.commit()

    try:
        service = GetContentIntelligenceContext(SqlAlchemyContentIntelligenceContextRepository())
        context = await service.execute(creator_id, content_id)

        assert [
            (item.metric_name, item.first_value, item.latest_value) for item in context.metrics
        ] == [
            ("reach", Decimal("7"), Decimal("7")),
            ("views", Decimal("10"), Decimal("13")),
        ]
        assert context.latest_feature_baseline is not None
        assert context.latest_feature_baseline.id == baseline_ids[1]
        assert context.latest_feature_baseline.features == _features(9)
        assert context.transcript_evidence.__dict__ == {
            "included_transcript_count": 2,
            "character_count_total": 13,
            "non_whitespace_character_count_total": 9,
            "line_count_total": 3,
            "whitespace_delimited_token_count_total": 4,
        }
        assert context.visual_observation_evidence.__dict__ == {
            "included_observation_count": 3,
            "contributing_media_asset_count": 2,
            "observation_kind_counts": {"cut": 1, "scene": 2},
        }
        assert "owned narrative" not in str(context)
        assert "foreign narrative" not in str(context)
        empty = await service.execute(creator_id, empty_content_id)
        assert empty.metrics == ()
        assert empty.latest_feature_baseline is None
        assert empty.transcript_evidence.__dict__ == {
            "included_transcript_count": 0,
            "character_count_total": 0,
            "non_whitespace_character_count_total": 0,
            "line_count_total": 0,
            "whitespace_delimited_token_count_total": 0,
        }
        assert empty.visual_observation_evidence.__dict__ == {
            "included_observation_count": 0,
            "contributing_media_asset_count": 0,
            "observation_kind_counts": {},
        }
        with pytest.raises(ContentIntelligenceContextNotFoundError):
            await service.execute(foreign_creator_id, content_id)
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentVisualObservation).where(
                    ContentVisualObservation.id.in_(observation_ids + [foreign_observation_id])
                )
            )
            await session.execute(
                delete(ContentTranscript).where(ContentTranscript.id.in_(transcript_ids))
            )
            await session.execute(
                delete(ContentFeatureBaseline).where(ContentFeatureBaseline.id.in_(baseline_ids))
            )
            await session.execute(
                delete(ContentMediaAsset).where(
                    ContentMediaAsset.id.in_(asset_ids + [foreign_asset_id])
                )
            )
            await session.execute(
                delete(ContentItem).where(
                    ContentItem.id.in_([content_id, empty_content_id, foreign_content_id])
                )
            )
            await session.execute(
                delete(ProviderPayload).where(ProviderPayload.id.in_(payload_ids))
            )
            await session.execute(
                delete(SocialAccount).where(SocialAccount.id.in_([account_id, foreign_account_id]))
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, foreign_creator_id]))
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_context_metrics_match_complete_history_beyond_one_thousand() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 11, tzinfo=UTC)
    creator_id, account_id, content_id, payload_id = uuid4(), uuid4(), uuid4(), uuid4()
    metric_ids = [uuid4() for _ in range(1002)]
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Complete metric history"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        session.add(
            ContentItem(
                id=content_id,
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(content_id),
                kind=ContentKind.SHORT_VIDEO,
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        session.add(
            ProviderPayload(
                id=payload_id,
                platform=SocialPlatform.INSTAGRAM,
                resource_type=ProviderResourceType.METRICS,
                external_id=str(payload_id),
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
                    id=metric_ids[index],
                    content_item_id=content_id,
                    provider_payload_id=payload_id,
                    metric_name="views",
                    metric_value=Decimal(index),
                    observed_at=now + timedelta(microseconds=index),
                    fetched_at=now,
                )
                for index in range(1001)
            ]
            + [
                MetricSnapshot(
                    id=metric_ids[-1],
                    content_item_id=content_id,
                    provider_payload_id=payload_id,
                    metric_name="zeta",
                    metric_value=Decimal("7"),
                    observed_at=now + timedelta(hours=1),
                    fetched_at=now,
                )
            ]
        )
        await session.commit()

    try:
        context_metrics = (
            await GetContentIntelligenceContext(
                SqlAlchemyContentIntelligenceContextRepository()
            ).execute(creator_id, content_id)
        ).metrics
        performance_metrics = await ContentPerformanceEvidence(
            SqlAlchemyContentPerformanceEvidenceRepository()
        ).execute(creator_id, content_id)

        assert context_metrics == performance_metrics
        assert [
            (item.metric_name, item.latest_value, item.observation_count)
            for item in context_metrics
        ] == [
            ("views", Decimal("1000"), 1001),
            ("zeta", Decimal("7"), 1),
        ]
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(ContentItem).where(ContentItem.id == content_id))
            await session.execute(delete(ProviderPayload).where(ProviderPayload.id == payload_id))
            await session.execute(delete(SocialAccount).where(SocialAccount.id == account_id))
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


def _features(caption_length: int) -> dict[str, object]:
    return {
        "schema_version": "1",
        "caption_present": True,
        "caption_length": caption_length,
        "hashtag_count": 1,
        "mention_count": 1,
        "duration_seconds": "12.000",
        "published_at_present": True,
    }
