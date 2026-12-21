import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from os import environ
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select, update

from app.analytics.content_feature_baselines import (
    BuildContentFeatureBaseline,
    ContentFeatureBaselineNotFoundError,
    GetLatestContentFeatureBaseline,
    MediaAnalysisSourceChangedError,
)
from app.content.models import (
    ContentFeatureBaseline,
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
    ContentTranscript,
    ContentVisualObservation,
)
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.content_feature_baseline_uow import (
    SqlAlchemyContentFeatureBaselineUnitOfWork,
)
from app.infrastructure.persistence.content_feature_baselines import (
    SqlAlchemyContentFeatureBaselineReadRepository,
)
from app.social.models import SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_content_feature_baselines_are_immutable_creator_scoped_and_concurrent_safe() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 8, tzinfo=UTC)
    creator_id, other_creator_id = uuid4(), uuid4()
    account_id, other_account_id = uuid4(), uuid4()
    content_id, other_content_id = uuid4(), uuid4()
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Feature creator"),
                Creator(id=other_creator_id, display_name="Other feature creator"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                account(account_id, creator_id, now),
                account(other_account_id, other_creator_id, now),
            ]
        )
        await session.flush()
        session.add_all(
            [
                content(content_id, account_id, "#first @creator", now),
                content(other_content_id, other_account_id, "#other", now),
            ]
        )
        await session.commit()
    try:
        first = await BuildContentFeatureBaseline(
            SqlAlchemyContentFeatureBaselineUnitOfWork()
        ).execute(creator_id, content_id)
        async with SessionLocal() as session:
            await session.execute(
                update(ContentItem)
                .where(ContentItem.id == content_id)
                .values(caption="#updated @creator")
            )
            await session.commit()

        second, third = await asyncio.gather(
            BuildContentFeatureBaseline(SqlAlchemyContentFeatureBaselineUnitOfWork()).execute(
                creator_id, content_id
            ),
            BuildContentFeatureBaseline(SqlAlchemyContentFeatureBaselineUnitOfWork()).execute(
                creator_id, content_id
            ),
        )
        reader = GetLatestContentFeatureBaseline(SqlAlchemyContentFeatureBaselineReadRepository())
        latest = await reader.execute(creator_id, content_id)
        foreign = await reader.execute(other_creator_id, content_id)
        async with SessionLocal() as session:
            persisted = list(
                await session.scalars(
                    select(ContentFeatureBaseline)
                    .where(ContentFeatureBaseline.content_item_id == content_id)
                    .order_by(ContentFeatureBaseline.version)
                )
            )

        assert sorted([second.version, third.version]) == [2, 3]
        assert [item.version for item in persisted] == [1, 2, 3]
        assert first.features == persisted[0].features
        assert first.features["caption_length"] == 15
        assert persisted[1].features["caption_length"] == 17
        assert persisted[2].features["caption_length"] == 17
        assert latest is not None and latest.version == 3
        assert foreign is None
        with pytest.raises(ContentFeatureBaselineNotFoundError):
            await BuildContentFeatureBaseline(SqlAlchemyContentFeatureBaselineUnitOfWork()).execute(
                other_creator_id, content_id
            )
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentFeatureBaseline).where(
                    ContentFeatureBaseline.content_item_id.in_([content_id, other_content_id])
                )
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, other_creator_id]))
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.integration
@pytest.mark.asyncio
async def test_feature_baseline_ignores_artifacts_on_referenced_assets() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 8, tzinfo=UTC)
    creator_id, account_id, content_id = uuid4(), uuid4(), uuid4()
    stored_asset_id, referenced_asset_id = uuid4(), uuid4()
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Stored artifact filtering"))
        await session.flush()
        session.add(account(account_id, creator_id, now))
        await session.flush()
        session.add(content(content_id, account_id, "", now))
        await session.flush()
        session.add_all(
            [
                ContentMediaAsset(
                    id=stored_asset_id,
                    content_item_id=content_id,
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key="opaque/stored.mp4",
                    media_kind=ContentMediaKind.VIDEO,
                    content_type="video/mp4",
                    byte_size=1,
                    sha256="a" * 64,
                ),
                ContentMediaAsset(
                    id=referenced_asset_id,
                    content_item_id=content_id,
                    source_url="https://provider.example/referenced",
                    acquisition_state=ContentMediaAcquisitionState.REFERENCED,
                    media_kind=ContentMediaKind.VIDEO,
                ),
                ContentTranscript(
                    media_asset_id=stored_asset_id,
                    language="en",
                    text="stored transcript",
                    sha256="b" * 64,
                ),
                ContentTranscript(
                    media_asset_id=referenced_asset_id,
                    language="en",
                    text="referenced transcript",
                    sha256="c" * 64,
                ),
                ContentVisualObservation(
                    media_asset_id=stored_asset_id,
                    observed_at_ms=0,
                    observation_kind="stored",
                    observation="stored observation",
                    sha256="d" * 64,
                ),
                ContentVisualObservation(
                    media_asset_id=referenced_asset_id,
                    observed_at_ms=0,
                    observation_kind="referenced",
                    observation="referenced observation",
                    sha256="e" * 64,
                ),
            ]
        )
        await session.commit()
    try:
        baseline = await BuildContentFeatureBaseline(
            SqlAlchemyContentFeatureBaselineUnitOfWork()
        ).execute(creator_id, content_id)
        assert baseline.features["transcript_count"] == 1
        assert baseline.features["visual_observation_count"] == 1
        assert baseline.features["visual_observation_kind_count"] == 1
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(ContentItem).where(ContentItem.id == content_id))
            await session.execute(delete(SocialAccount).where(SocialAccount.id == account_id))
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_stale_media_analysis_source_does_not_persist_in_postgres() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 8, tzinfo=UTC)
    creator_id, account_id, content_id, asset_id = uuid4(), uuid4(), uuid4(), uuid4()
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Stale source creator"))
        await session.flush()
        session.add(account(account_id, creator_id, now))
        await session.flush()
        session.add(content(content_id, account_id, "#first", now))
        session.add(
            ContentMediaAsset(
                id=asset_id,
                content_item_id=content_id,
                acquisition_state=ContentMediaAcquisitionState.STORED,
                storage_key="opaque/first.mp4",
                media_kind=ContentMediaKind.VIDEO,
                content_type="video/mp4",
                byte_size=100,
                sha256="a" * 64,
            )
        )
        await session.commit()

    started = asyncio.Event()
    release = asyncio.Event()

    class SlowAnalyzer:
        async def analyze(self, media_assets: object) -> None:
            started.set()
            await release.wait()
            return None

    try:
        task = asyncio.create_task(
            BuildContentFeatureBaseline(
                SqlAlchemyContentFeatureBaselineUnitOfWork(), SlowAnalyzer()
            ).execute(creator_id, content_id)
        )
        await started.wait()
        async with SessionLocal() as session:
            await session.execute(
                update(ContentMediaAsset)
                .where(ContentMediaAsset.id == asset_id)
                .values(storage_key="opaque/second.mp4", sha256="b" * 64)
            )
            await session.commit()
        release.set()

        with pytest.raises(MediaAnalysisSourceChangedError):
            await task

        async with SessionLocal() as session:
            persisted = list(
                await session.scalars(
                    select(ContentFeatureBaseline).where(
                        ContentFeatureBaseline.content_item_id == content_id
                    )
                )
            )
        assert persisted == []
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(ContentItem).where(ContentItem.id == content_id))
            await session.execute(delete(SocialAccount).where(SocialAccount.id == account_id))
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_phase_three_persists_current_caption_after_media_analysis_in_postgres() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 8, tzinfo=UTC)
    creator_id, account_id, content_id, asset_id = uuid4(), uuid4(), uuid4(), uuid4()
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Current facts creator"))
        await session.flush()
        session.add(account(account_id, creator_id, now))
        await session.flush()
        session.add(content(content_id, account_id, "#old", now))
        session.add(
            ContentMediaAsset(
                id=asset_id,
                content_item_id=content_id,
                acquisition_state=ContentMediaAcquisitionState.STORED,
                storage_key="opaque/video.mp4",
                media_kind=ContentMediaKind.VIDEO,
                content_type="video/mp4",
                byte_size=100,
                sha256="a" * 64,
            )
        )
        await session.commit()

    started = asyncio.Event()
    release = asyncio.Event()

    class SlowAnalyzer:
        async def analyze(self, media_assets: object) -> None:
            started.set()
            await release.wait()
            return None

    try:
        task = asyncio.create_task(
            BuildContentFeatureBaseline(
                SqlAlchemyContentFeatureBaselineUnitOfWork(), SlowAnalyzer()
            ).execute(creator_id, content_id)
        )
        await started.wait()
        async with SessionLocal() as session:
            await session.execute(
                update(ContentItem)
                .where(ContentItem.id == content_id)
                .values(caption="#current @creator")
            )
            await session.commit()
        release.set()

        baseline = await task

        assert baseline.features["caption_length"] == len("#current @creator")
        assert baseline.features["mention_count"] == 1
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(ContentItem).where(ContentItem.id == content_id))
            await session.execute(delete(SocialAccount).where(SocialAccount.id == account_id))
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


def account(account_id: UUID, creator_id: UUID, now: datetime) -> SocialAccount:
    return SocialAccount(
        id=account_id,
        creator_id=creator_id,
        platform=SocialPlatform.INSTAGRAM,
        external_account_id=f"feature-{uuid4()}",
        raw_payload={},
        fetched_at=now,
    )


def content(content_id: UUID, account_id: UUID, caption: str, now: datetime) -> ContentItem:
    return ContentItem(
        id=content_id,
        social_account_id=account_id,
        platform=SocialPlatform.INSTAGRAM,
        external_content_id=f"content-{uuid4()}",
        kind=ContentKind.SHORT_VIDEO,
        caption=caption,
        permalink=None,
        published_at=now,
        duration_seconds=Decimal("12.500"),
        raw_payload={},
        fetched_at=now,
    )
