import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from os import environ
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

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
from app.infrastructure.persistence.content_brief_outcome_snapshot_uow import (
    SqlAlchemyContentBriefOutcomeSnapshotUnitOfWork,
)
from app.infrastructure.persistence.content_brief_outcome_snapshots import (
    SqlAlchemyContentBriefOutcomeSnapshotReadRepository,
)
from app.infrastructure.persistence.content_intelligence_context import (
    SqlAlchemyContentIntelligenceContextRepository,
)
from app.planning.content_brief_outcome_snapshots import (
    CaptureContentBriefOutcomeSnapshot,
    ContentBriefOutcomeSnapshotNotFoundError,
    GetLatestContentBriefOutcomeSnapshot,
)
from app.planning.models import ContentBrief, ContentBriefOutcomeSnapshot, ContentBriefStatus
from app.social.models import ProviderPayload, ProviderResourceType, SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_outcome_snapshots_are_owned_immutable_decimal_safe_and_concurrent() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    now = datetime(2026, 9, 9, tzinfo=UTC)
    (
        creator_id,
        foreign_id,
        account_id,
        content_id,
        empty_content_id,
        baseline_id,
        brief_id,
        empty_brief_id,
        payload_id,
        feature_id,
        asset_id,
        transcript_id,
        observation_id,
        legacy_snapshot_id,
    ) = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Snapshot"),
                Creator(id=foreign_id, display_name="Foreign"),
            ]
        )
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
        session.add_all(
            [
                CreatorProfileBaseline(
                    id=baseline_id,
                    creator_id=creator_id,
                    version=1,
                    schema_version="2",
                    evidence={},
                ),
                ContentItem(
                    id=content_id,
                    social_account_id=account_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=str(content_id),
                    kind=ContentKind.SHORT_VIDEO,
                    raw_payload={},
                    fetched_at=now,
                ),
                ContentItem(
                    id=empty_content_id,
                    social_account_id=account_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=str(empty_content_id),
                    kind=ContentKind.SHORT_VIDEO,
                    raw_payload={},
                    fetched_at=now,
                ),
                ContentBrief(
                    id=brief_id,
                    creator_id=creator_id,
                    source_creator_profile_baseline_id=baseline_id,
                    published_content_item_id=content_id,
                    status=ContentBriefStatus.PUBLISHED.value,
                    objective="o",
                    concept="c",
                    hook="h",
                    intended_content_format="short_video",
                ),
                ContentBrief(
                    id=empty_brief_id,
                    creator_id=creator_id,
                    source_creator_profile_baseline_id=baseline_id,
                    published_content_item_id=empty_content_id,
                    status=ContentBriefStatus.PUBLISHED.value,
                    objective="empty",
                    concept="empty",
                    hook="empty",
                    intended_content_format="short_video",
                ),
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
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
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
                ContentMediaAsset(
                    id=asset_id,
                    content_item_id=content_id,
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key=str(asset_id),
                    media_kind=ContentMediaKind.VIDEO,
                    content_type="video/mp4",
                    byte_size=1,
                    sha256="b" * 64,
                    created_at=now,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                MetricSnapshot(
                    content_item_id=content_id,
                    provider_payload_id=payload_id,
                    metric_name="views",
                    metric_value=Decimal("10.125"),
                    observed_at=now,
                    fetched_at=now,
                ),
                ContentTranscript(
                    id=transcript_id,
                    media_asset_id=asset_id,
                    language="en",
                    text="Hi\nмир",
                    sha256="c" * 64,
                    created_at=now,
                ),
                ContentVisualObservation(
                    id=observation_id,
                    media_asset_id=asset_id,
                    observed_at_ms=20,
                    observation_kind="scene",
                    observation="must not persist in snapshot evidence",
                    sha256="d" * 64,
                    created_at=now,
                ),
            ]
        )
        await session.commit()
    try:

        def service() -> CaptureContentBriefOutcomeSnapshot:
            return CaptureContentBriefOutcomeSnapshot(
                GetContentIntelligenceContext(SqlAlchemyContentIntelligenceContextRepository()),
                SqlAlchemyContentBriefOutcomeSnapshotUnitOfWork(),
            )

        first, second = await asyncio.gather(
            service().execute(creator_id, brief_id), service().execute(creator_id, brief_id)
        )
        assert {first.version, second.version} == {1, 2}
        latest = await GetLatestContentBriefOutcomeSnapshot(
            SqlAlchemyContentBriefOutcomeSnapshotReadRepository()
        ).execute(creator_id, brief_id)
        assert (
            latest is not None
            and latest.version == 2
            and latest.metrics[0].first_value == Decimal("10.125")
            and latest.content_intelligence_context is not None
        )
        assert latest.content_intelligence_context.latest_feature_baseline is not None
        assert latest.content_intelligence_context.latest_feature_baseline.id == feature_id
        assert latest.content_intelligence_context.transcript_evidence.character_count_total == 6
        assert latest.content_intelligence_context.visual_observation_evidence == (
            latest.content_intelligence_context.visual_observation_evidence.__class__(
                1, 1, {"scene": 1}
            )
        )
        async with SessionLocal() as session:
            persisted = (
                await session.scalars(
                    select(ContentBriefOutcomeSnapshot).where(
                        ContentBriefOutcomeSnapshot.content_brief_id == brief_id
                    )
                )
            ).all()
        evidence_metrics = [
            cast(list[dict[str, object]], row.evidence["metrics"]) for row in persisted
        ]
        assert {metrics[0]["first_value"] for metrics in evidence_metrics} == {"10.125000"}
        assert all(row.schema_version == "2" for row in persisted)
        assert all(
            row.evidence["content_intelligence_context"]
            == {
                "published_content_item_id": str(content_id),
                "latest_feature_baseline": {
                    "id": str(feature_id),
                    "version": 1,
                    "schema_version": "1",
                    "features": {
                        "schema_version": "1",
                        "caption_present": True,
                        "caption_length": 2,
                        "hashtag_count": 0,
                        "mention_count": 0,
                        "duration_seconds": None,
                        "published_at_present": True,
                    },
                    "created_at": now.isoformat(),
                },
                "transcript_evidence": {
                    "included_transcript_count": 1,
                    "character_count_total": 6,
                    "non_whitespace_character_count_total": 5,
                    "line_count_total": 2,
                    "whitespace_delimited_token_count_total": 2,
                },
                "visual_observation_evidence": {
                    "included_observation_count": 1,
                    "contributing_media_asset_count": 1,
                    "observation_kind_counts": {"scene": 1},
                },
            }
            for row in persisted
        )
        assert "must not persist in snapshot evidence" not in str(
            [row.evidence for row in persisted]
        )
        with pytest.raises(ContentBriefOutcomeSnapshotNotFoundError):
            await service().execute(foreign_id, brief_id)
        async with SessionLocal() as session:
            count = len(
                (
                    await session.scalars(
                        select(ContentBriefOutcomeSnapshot).where(
                            ContentBriefOutcomeSnapshot.content_brief_id == brief_id
                        )
                    )
                ).all()
            )
        assert count == 2
        empty_snapshot = await service().execute(creator_id, empty_brief_id)
        assert empty_snapshot.metrics == ()
        async with SessionLocal() as session:
            empty_persisted = await session.scalar(
                select(ContentBriefOutcomeSnapshot).where(
                    ContentBriefOutcomeSnapshot.content_brief_id == empty_brief_id
                )
            )
        assert empty_persisted is not None
        assert empty_persisted.evidence["metrics"] == []
        assert empty_persisted.evidence["content_intelligence_context"] == {
            "published_content_item_id": str(empty_content_id),
            "latest_feature_baseline": None,
            "transcript_evidence": {
                "included_transcript_count": 0,
                "character_count_total": 0,
                "non_whitespace_character_count_total": 0,
                "line_count_total": 0,
                "whitespace_delimited_token_count_total": 0,
            },
            "visual_observation_evidence": {
                "included_observation_count": 0,
                "contributing_media_asset_count": 0,
                "observation_kind_counts": {},
            },
        }
        async with SessionLocal() as session:
            session.add(
                ContentBriefOutcomeSnapshot(
                    id=legacy_snapshot_id,
                    creator_id=creator_id,
                    content_brief_id=empty_brief_id,
                    published_content_item_id=empty_content_id,
                    version=2,
                    schema_version="1",
                    evidence={"schema_version": "1", "metrics": []},
                )
            )
            await session.commit()
        empty_latest = await GetLatestContentBriefOutcomeSnapshot(
            SqlAlchemyContentBriefOutcomeSnapshotReadRepository()
        ).execute(creator_id, empty_brief_id)
        assert (
            empty_latest is not None
            and empty_latest.metrics == ()
            and empty_latest.schema_version == "1"
            and empty_latest.content_intelligence_context is None
        )
        assert (
            await GetLatestContentBriefOutcomeSnapshot(
                SqlAlchemyContentBriefOutcomeSnapshotReadRepository()
            ).execute(foreign_id, brief_id)
            is None
        )
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentBriefOutcomeSnapshot).where(
                    ContentBriefOutcomeSnapshot.content_brief_id.in_([brief_id, empty_brief_id])
                )
            )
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
                delete(ContentBrief).where(ContentBrief.id.in_([brief_id, empty_brief_id]))
            )
            await session.execute(
                delete(ContentItem).where(ContentItem.id.in_([content_id, empty_content_id]))
            )
            await session.execute(delete(ProviderPayload).where(ProviderPayload.id == payload_id))
            await session.execute(delete(SocialAccount).where(SocialAccount.id == account_id))
            await session.execute(
                delete(CreatorProfileBaseline).where(CreatorProfileBaseline.id == baseline_id)
            )
            await session.execute(delete(Creator).where(Creator.id.in_([creator_id, foreign_id])))
            await session.commit()
        await engine.dispose()
