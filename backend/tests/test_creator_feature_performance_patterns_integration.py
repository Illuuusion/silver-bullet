from datetime import UTC, datetime
from decimal import Decimal
from os import environ
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import delete

from app.analytics.creator_feature_performance_patterns import (
    BuildCreatorFeaturePerformancePatterns,
    GetLatestCreatorFeaturePerformancePatterns,
)
from app.content.models import ContentFeatureBaseline, ContentItem, ContentKind, MetricSnapshot
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.creator_feature_performance_pattern_uow import (
    SqlAlchemyCreatorFeaturePerformancePatternUnitOfWork,
)
from app.infrastructure.persistence.creator_feature_performance_patterns import (
    SqlAlchemyCreatorFeaturePerformancePatternReadRepository,
)
from app.social.models import ProviderPayload, ProviderResourceType, SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_creator_feature_performance_patterns_persist_versioned_lineage_in_postgres() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 13, tzinfo=UTC)
    creator_id, account_id = uuid4(), uuid4()
    content_ids = [uuid4() for _ in range(4)]
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Pattern creator"))
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=f"patterns-{uuid4()}",
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        for content_id in content_ids:
            session.add(
                ContentItem(
                    id=content_id,
                    social_account_id=account_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=f"patterns-content-{uuid4()}",
                    kind=ContentKind.SHORT_VIDEO,
                    caption=None,
                    permalink=None,
                    published_at=now,
                    duration_seconds=Decimal("10"),
                    raw_payload={},
                    fetched_at=now,
                )
            )
        await session.flush()
        for index, content_id in enumerate(content_ids):
            payload_id = uuid4()
            session.add(
                ProviderPayload(
                    id=payload_id,
                    platform=SocialPlatform.INSTAGRAM,
                    resource_type=ProviderResourceType.METRICS,
                    external_id=f"patterns-payload-{uuid4()}",
                    social_account_id=account_id,
                    content_item_id=content_id,
                    payload_sha256=f"{index:064x}",
                    payload={},
                    fetched_at=now,
                )
            )
            await session.flush()
            session.add(
                ContentFeatureBaseline(
                    content_item_id=content_id,
                    version=1,
                    schema_version="3",
                    features={
                        "media_structure": {"duration_ms": (index + 1) * 1000, "has_audio": True},
                        "video_structure": {"cuts_per_minute": str(index + 1)},
                        "audio_structure": {"classification": "unknown"},
                        "transcript_whitespace_delimited_token_count_total": index + 1,
                        "transcript_line_count_total": index + 1,
                        "visual_observation_count": index + 1,
                        "visual_observation_kind_count": index + 1,
                    },
                )
            )
            session.add(
                MetricSnapshot(
                    content_item_id=content_id,
                    provider_payload_id=payload_id,
                    metric_name="views",
                    metric_value=Decimal((index + 1) * 10),
                    observed_at=now,
                    fetched_at=now,
                )
            )
        await session.commit()
    try:
        service = BuildCreatorFeaturePerformancePatterns(
            SqlAlchemyCreatorFeaturePerformancePatternUnitOfWork()
        )
        first = await service.execute(creator_id)
        second = await service.execute(creator_id)
        latest = await GetLatestCreatorFeaturePerformancePatterns(
            SqlAlchemyCreatorFeaturePerformancePatternReadRepository()
        ).execute(creator_id)

        assert (first.version, second.version, latest.version) == (1, 2, 2)
        assert first.patterns[0].feature_schema_versions
        assert first.patterns[0].group_a.source_content_item_ids
        assert latest.patterns[0].group_a.source_content_item_ids
        assert len(cast(list[object], first.lineage["content_feature_baselines"])) == 4
        assert len(cast(list[object], first.lineage["latest_metric_snapshots"])) == 4
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()
