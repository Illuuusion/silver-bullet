import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from os import environ
from typing import cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select

from app.analytics.creator_profile_baselines import (
    BuildCreatorProfileBaseline,
    GetLatestCreatorProfileBaseline,
)
from app.analytics.performance_evidence import CreatorMetricEvidence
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
from app.creators.models import Creator, CreatorProfileBaseline
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.creator_profile_baseline_uow import (
    SqlAlchemyCreatorProfileBaselineUnitOfWork,
)
from app.infrastructure.persistence.creator_profile_baselines import (
    SqlAlchemyCreatorProfileBaselineReadRepository,
)
from app.planning.models import (
    ContentBrief,
    ContentBriefOutcomeLearning,
    ContentBriefOutcomeSnapshot,
    ContentBriefStatus,
)
from app.social.models import SocialAccount, SocialPlatform


class StaticEvidence:
    def __init__(self, maximum_value: Decimal) -> None:
        self._maximum_value = maximum_value

    async def execute(self, creator_id: UUID) -> tuple[CreatorMetricEvidence, ...]:
        return (
            CreatorMetricEvidence(
                metric_name="views",
                minimum_value=Decimal("10.125"),
                median_value=Decimal("11.5"),
                maximum_value=self._maximum_value,
                earliest_observed_at=datetime(2026, 9, 8, tzinfo=UTC),
                latest_observed_at=datetime(2026, 9, 9, tzinfo=UTC),
                contributing_content_count=2,
                observation_count=3,
            ),
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_creator_profile_baselines_are_versioned_immutable_and_creator_scoped() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    creator_id, other_creator_id = uuid4(), uuid4()
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Baseline creator"),
                Creator(id=other_creator_id, display_name="Other baseline creator"),
            ]
        )
        await session.commit()
    try:
        first = await BuildCreatorProfileBaseline(
            StaticEvidence(Decimal("12.875")),
            SqlAlchemyCreatorProfileBaselineUnitOfWork(),
        ).execute(creator_id)
        second = await BuildCreatorProfileBaseline(
            StaticEvidence(Decimal("15.875")),
            SqlAlchemyCreatorProfileBaselineUnitOfWork(),
        ).execute(creator_id)

        reader = GetLatestCreatorProfileBaseline(SqlAlchemyCreatorProfileBaselineReadRepository())
        latest = await reader.execute(creator_id)
        foreign = await reader.execute(other_creator_id)
        async with SessionLocal() as session:
            persisted = list(
                (
                    await session.scalars(
                        select(CreatorProfileBaseline)
                        .where(CreatorProfileBaseline.creator_id == creator_id)
                        .order_by(CreatorProfileBaseline.version)
                    )
                ).all()
            )

        assert first.version == 1
        assert second.version == 2
        assert metric_distributions(first.evidence)[0]["median_value"] == "11.5"
        assert latest is not None and latest.id == second.id
        assert foreign is None
        assert [item.version for item in persisted] == [1, 2]
        assert metric_distributions(persisted[0].evidence)[0]["median_value"] == "11.5"
        assert metric_distributions(persisted[1].evidence)[0]["median_value"] == "11.5"
        assert metric_distributions(persisted[0].evidence)[0]["maximum_value"] == "12.875"
        assert metric_distributions(persisted[1].evidence)[0]["maximum_value"] == "15.875"
        assert persisted[1].evidence["content_feature_evidence"] == empty_feature_evidence()
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(CreatorProfileBaseline).where(
                    CreatorProfileBaseline.creator_id.in_([creator_id, other_creator_id])
                )
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, other_creator_id]))
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_latest_creator_profile_baseline_preserves_persisted_schema_v1_evidence() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    creator_id, other_creator_id = uuid4(), uuid4()
    legacy_evidence: dict[str, object] = {
        "schema_version": "1",
        "metrics": [
            {
                "metric_name": "views",
                "first_value": "10.125",
                "first_observed_at": "2026-09-08T00:00:00+00:00",
                "latest_value": "12.875",
                "latest_observed_at": "2026-09-09T00:00:00+00:00",
                "absolute_change": "2.750",
                "contributing_content_count": 2,
                "observation_count": 3,
            }
        ],
    }
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Legacy profile creator"),
                Creator(id=other_creator_id, display_name="Other legacy profile creator"),
            ]
        )
        await session.flush()
        session.add(
            CreatorProfileBaseline(
                creator_id=creator_id,
                version=1,
                schema_version="1",
                evidence=legacy_evidence,
            )
        )
        await session.commit()
    try:
        reader = GetLatestCreatorProfileBaseline(SqlAlchemyCreatorProfileBaselineReadRepository())
        baseline = await reader.execute(creator_id)
        foreign = await reader.execute(other_creator_id)

        assert baseline is not None
        assert baseline.schema_version == "1"
        assert baseline.version == 1
        assert baseline.evidence == legacy_evidence
        assert foreign is None
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(CreatorProfileBaseline).where(
                    CreatorProfileBaseline.creator_id.in_([creator_id, other_creator_id])
                )
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, other_creator_id]))
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_creator_profile_v5_uses_latest_owned_content_feature_baselines() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 8, tzinfo=UTC)
    creator_id, other_creator_id = uuid4(), uuid4()
    account_id, other_account_id = uuid4(), uuid4()
    content_id, second_content_id, other_content_id = uuid4(), uuid4(), uuid4()
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Feature evidence creator"),
                Creator(id=other_creator_id, display_name="Other feature evidence creator"),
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
                content(content_id, account_id, now),
                content(second_content_id, account_id, now),
                content(other_content_id, other_account_id, now),
            ]
        )
        await session.flush()
        session.add_all(
            [
                feature_baseline(content_id, 1, caption_length=3, now=now),
                feature_baseline(content_id, 2, caption_length=7, now=now),
                feature_baseline(second_content_id, 1, caption_length=5, now=now),
                feature_baseline(other_content_id, 1, caption_length=99, now=now),
            ]
        )
        await session.commit()
    try:
        baseline = await BuildCreatorProfileBaseline(
            StaticEvidence(Decimal("12.875")),
            SqlAlchemyCreatorProfileBaselineUnitOfWork(),
        ).execute(creator_id)
        feature_evidence = feature_evidence_payload(baseline.evidence)

        assert baseline.schema_version == "7"
        assert feature_evidence["content_items_covered"] == 2
        assert feature_evidence["caption_present_content_count"] == 2
        assert feature_evidence["caption_characters_total"] == 12
        assert feature_evidence["hashtag_total"] == 2
        assert feature_evidence["mention_total"] == 2
        assert feature_evidence["duration_present_content_count"] == 2
        assert feature_evidence["published_at_present_content_count"] == 2
        assert [source["content_item_id"] for source in feature_sources(feature_evidence)] == [
            str(item) for item in sorted([content_id, second_content_id])
        ]
        assert [source["version"] for source in feature_sources(feature_evidence)] == [
            2 if source["content_item_id"] == str(content_id) else 1
            for source in feature_sources(feature_evidence)
        ]
        assert baseline.evidence["outcome_learning_evidence"] == {"total_count": 0, "latest": []}
        assert baseline.evidence["transcript_evidence"] == empty_transcript_evidence()
        assert (
            baseline.evidence["visual_observation_evidence"] == empty_visual_observation_evidence()
        )
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(CreatorProfileBaseline).where(
                    CreatorProfileBaseline.creator_id.in_([creator_id, other_creator_id])
                )
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, other_creator_id]))
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_creator_profile_v5_persists_bounded_owned_outcome_learning_evidence() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 9, tzinfo=UTC)
    creator_id, foreign_creator_id = uuid4(), uuid4()
    account_id, foreign_account_id = uuid4(), uuid4()
    content_id, foreign_content_id = uuid4(), uuid4()
    seed_baseline_id, foreign_baseline_id = uuid4(), uuid4()
    brief_id, foreign_brief_id = uuid4(), uuid4()
    snapshot_id, foreign_snapshot_id = uuid4(), uuid4()
    owned_learning_ids = [uuid4() for _ in range(21)]
    foreign_learning_id = uuid4()

    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Learning profile creator"),
                Creator(id=foreign_creator_id, display_name="Foreign learning creator"),
                CreatorProfileBaseline(
                    id=seed_baseline_id,
                    creator_id=creator_id,
                    version=1,
                    schema_version="2",
                    evidence={"schema_version": "2", "metrics": []},
                    created_at=now,
                ),
                CreatorProfileBaseline(
                    id=foreign_baseline_id,
                    creator_id=foreign_creator_id,
                    version=1,
                    schema_version="2",
                    evidence={"schema_version": "2", "metrics": []},
                    created_at=now,
                ),
                account(account_id, creator_id, now),
                account(foreign_account_id, foreign_creator_id, now),
            ]
        )
        await session.flush()
        session.add_all(
            [
                content(content_id, account_id, now),
                content(foreign_content_id, foreign_account_id, now),
            ]
        )
        session.add_all(
            [
                planning_brief(brief_id, creator_id, seed_baseline_id, content_id, now),
                planning_brief(
                    foreign_brief_id,
                    foreign_creator_id,
                    foreign_baseline_id,
                    foreign_content_id,
                    now,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                outcome_snapshot(snapshot_id, creator_id, brief_id, content_id, now),
                outcome_snapshot(
                    foreign_snapshot_id,
                    foreign_creator_id,
                    foreign_brief_id,
                    foreign_content_id,
                    now,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                ContentBriefOutcomeLearning(
                    id=learning_id,
                    creator_id=creator_id,
                    content_brief_id=brief_id,
                    outcome_snapshot_id=snapshot_id,
                    what_worked=f"Worked {index}",
                    what_to_change=f"Change {index}",
                    created_at=now,
                )
                for index, learning_id in enumerate(owned_learning_ids)
            ]
            + [
                ContentBriefOutcomeLearning(
                    id=foreign_learning_id,
                    creator_id=foreign_creator_id,
                    content_brief_id=foreign_brief_id,
                    outcome_snapshot_id=foreign_snapshot_id,
                    what_worked="Foreign worked",
                    what_to_change="Foreign change",
                    created_at=now,
                )
            ]
        )
        await session.commit()

    try:
        baseline = await BuildCreatorProfileBaseline(
            StaticEvidence(Decimal("12.875")),
            SqlAlchemyCreatorProfileBaselineUnitOfWork(),
        ).execute(creator_id)
        latest = await GetLatestCreatorProfileBaseline(
            SqlAlchemyCreatorProfileBaselineReadRepository()
        ).execute(creator_id)
        learning_evidence = cast(dict[str, object], baseline.evidence["outcome_learning_evidence"])
        entries = cast(list[dict[str, object]], learning_evidence["latest"])

        assert baseline.schema_version == "7"
        assert learning_evidence["total_count"] == 21
        assert [entry["learning_id"] for entry in entries] == [
            str(item) for item in sorted(owned_learning_ids, reverse=True)[:20]
        ]
        assert all(entry["learning_id"] != str(foreign_learning_id) for entry in entries)
        expected_fields = {
            "learning_id",
            "content_brief_id",
            "outcome_snapshot_id",
            "what_worked",
            "what_to_change",
            "created_at",
        }
        assert all(set(entry) == expected_fields for entry in entries)
        assert latest is not None and latest.evidence == baseline.evidence
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentBriefOutcomeLearning).where(
                    ContentBriefOutcomeLearning.id.in_(owned_learning_ids + [foreign_learning_id])
                )
            )
            await session.execute(
                delete(ContentBriefOutcomeSnapshot).where(
                    ContentBriefOutcomeSnapshot.id.in_([snapshot_id, foreign_snapshot_id])
                )
            )
            await session.execute(
                delete(ContentBrief).where(ContentBrief.id.in_([brief_id, foreign_brief_id]))
            )
            await session.execute(
                delete(ContentItem).where(ContentItem.id.in_([content_id, foreign_content_id]))
            )
            await session.execute(
                delete(SocialAccount).where(SocialAccount.id.in_([account_id, foreign_account_id]))
            )
            await session.execute(
                delete(CreatorProfileBaseline).where(
                    CreatorProfileBaseline.creator_id.in_([creator_id, foreign_creator_id])
                )
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, foreign_creator_id]))
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_creator_profile_v5_persists_bounded_owned_transcript_evidence() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 10, tzinfo=UTC)
    creator_id, foreign_creator_id = uuid4(), uuid4()
    account_id, foreign_account_id = uuid4(), uuid4()
    content_id, foreign_content_id = uuid4(), uuid4()
    media_asset_id, foreign_media_asset_id = uuid4(), uuid4()
    owned_transcript_ids = [uuid4() for _ in range(101)]
    foreign_transcript_id = uuid4()
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Transcript profile creator"),
                Creator(id=foreign_creator_id, display_name="Foreign transcript creator"),
                account(account_id, creator_id, now),
                account(foreign_account_id, foreign_creator_id, now),
            ]
        )
        await session.flush()
        session.add_all(
            [
                content(content_id, account_id, now),
                content(foreign_content_id, foreign_account_id, now),
                ContentMediaAsset(
                    id=media_asset_id,
                    content_item_id=content_id,
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key="opaque/owned",
                    media_kind=ContentMediaKind.VIDEO,
                    content_type="video/mp4",
                    byte_size=1,
                    sha256="a" * 64,
                    created_at=now,
                ),
                ContentMediaAsset(
                    id=foreign_media_asset_id,
                    content_item_id=foreign_content_id,
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key="opaque/foreign",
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
                ContentTranscript(
                    id=transcript_id,
                    media_asset_id=media_asset_id,
                    language="en",
                    text="A",
                    sha256=f"{index:064x}",
                    created_at=now,
                )
                for index, transcript_id in enumerate(owned_transcript_ids)
            ]
            + [
                ContentTranscript(
                    id=foreign_transcript_id,
                    media_asset_id=foreign_media_asset_id,
                    language="en",
                    text="foreign transcript",
                    sha256="f" * 64,
                    created_at=now,
                )
            ]
        )
        await session.commit()

    try:
        baseline = await BuildCreatorProfileBaseline(
            StaticEvidence(Decimal("12.875")),
            SqlAlchemyCreatorProfileBaselineUnitOfWork(),
        ).execute(creator_id)
        latest = await GetLatestCreatorProfileBaseline(
            SqlAlchemyCreatorProfileBaselineReadRepository()
        ).execute(creator_id)
        transcript_evidence = cast(dict[str, object], baseline.evidence["transcript_evidence"])
        sources = cast(list[dict[str, object]], transcript_evidence["newest_sources"])
        selected_ids = sorted(owned_transcript_ids, reverse=True)[:100]

        assert baseline.schema_version == "7"
        assert transcript_evidence["included_transcript_count"] == 100
        assert transcript_evidence["character_count_total"] == 100
        assert transcript_evidence["non_whitespace_character_count_total"] == 100
        assert transcript_evidence["line_count_total"] == 100
        assert transcript_evidence["whitespace_delimited_token_count_total"] == 100
        assert [source["transcript_id"] for source in sources] == [
            str(transcript_id) for transcript_id in selected_ids[:20]
        ]
        assert all(source["media_asset_id"] == str(media_asset_id) for source in sources)
        assert len(sources) == 20
        assert latest is not None and latest.evidence == baseline.evidence
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentTranscript).where(
                    ContentTranscript.id.in_(owned_transcript_ids + [foreign_transcript_id])
                )
            )
            await session.execute(
                delete(ContentMediaAsset).where(
                    ContentMediaAsset.id.in_([media_asset_id, foreign_media_asset_id])
                )
            )
            await session.execute(
                delete(ContentItem).where(ContentItem.id.in_([content_id, foreign_content_id]))
            )
            await session.execute(
                delete(SocialAccount).where(SocialAccount.id.in_([account_id, foreign_account_id]))
            )
            await session.execute(
                delete(CreatorProfileBaseline).where(
                    CreatorProfileBaseline.creator_id.in_([creator_id, foreign_creator_id])
                )
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, foreign_creator_id]))
            )
            await session.commit()
        await engine.dispose()


def metric_distributions(evidence: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], evidence["metric_distributions"])


def feature_evidence_payload(evidence: dict[str, object]) -> dict[str, object]:
    return cast(dict[str, object], evidence["content_feature_evidence"])


def feature_sources(feature_evidence: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], feature_evidence["sources"])


def empty_feature_evidence() -> dict[str, object]:
    return {
        "content_items_covered": 0,
        "caption_present_content_count": 0,
        "caption_characters_total": 0,
        "hashtag_total": 0,
        "mention_total": 0,
        "duration_present_content_count": 0,
        "published_at_present_content_count": 0,
        "sources": [],
    }


def empty_transcript_evidence() -> dict[str, object]:
    return {
        "included_transcript_count": 0,
        "character_count_total": 0,
        "non_whitespace_character_count_total": 0,
        "line_count_total": 0,
        "whitespace_delimited_token_count_total": 0,
        "newest_sources": [],
    }


def empty_visual_observation_evidence() -> dict[str, object]:
    return {
        "included_observation_count": 0,
        "contributing_media_asset_count": 0,
        "observation_kind_counts": {},
        "newest_sources": [],
    }


@pytest.mark.integration
@pytest.mark.asyncio
async def test_creator_profile_v6_aggregates_bounded_owned_content_understanding_features() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 12, tzinfo=UTC)
    creator_id, foreign_creator_id = uuid4(), uuid4()
    account_id, foreign_account_id = uuid4(), uuid4()
    content_ids = [UUID(int=index + 1) for index in range(102)]
    foreign_content_id = uuid4()
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Understanding creator"),
                Creator(id=foreign_creator_id, display_name="Foreign understanding creator"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                account(account_id, creator_id, now),
                account(foreign_account_id, foreign_creator_id, now),
            ]
        )
        await session.flush()
        session.add_all(
            [content(content_id, account_id, now) for content_id in content_ids]
            + [content(foreign_content_id, foreign_account_id, now)]
        )
        await session.flush()
        session.add_all(
            [
                content_understanding_feature_baseline(
                    content_id,
                    index + 1,
                    schema_version="3" if index == 0 else "2",
                    transcript_present=index % 2 == 0,
                    visual_present=index % 3 == 0,
                    now=now,
                )
                for index, content_id in enumerate(content_ids)
            ]
            + [
                content_understanding_feature_baseline(
                    foreign_content_id,
                    999,
                    transcript_present=True,
                    visual_present=True,
                    now=now,
                )
            ]
        )
        await session.commit()
    try:
        baseline = await BuildCreatorProfileBaseline(
            StaticEvidence(Decimal("12.875")),
            SqlAlchemyCreatorProfileBaselineUnitOfWork(),
        ).execute(creator_id)
        latest = await GetLatestCreatorProfileBaseline(
            SqlAlchemyCreatorProfileBaselineReadRepository()
        ).execute(creator_id)
        async with SessionLocal() as session:
            persisted = await session.get(CreatorProfileBaseline, baseline.id)

        evidence = cast(dict[str, object], baseline.evidence["content_understanding_evidence"])
        assert baseline.schema_version == "7"
        assert evidence == {
            "creator_owned_content_item_count": 102,
            "content_items_with_feature_baseline_count": 102,
            "content_items_with_schema_v2_feature_evidence_count": 101,
            "content_items_considered_count": 100,
            "transcript_evidence_content_count": 50,
            "transcript_evidence_content_ratio": "0.5",
            "visual_evidence_content_count": 34,
            "visual_evidence_content_ratio": "0.34",
            "median_transcript_count": "50.5",
            "median_transcript_character_count_total": "505",
            "median_transcript_non_whitespace_character_count_total": "404",
            "median_transcript_line_count_total": "101",
            "median_transcript_whitespace_delimited_token_count_total": "151.5",
            "median_visual_observation_count": "50.5",
            "median_visual_contributing_media_asset_count": "0",
            "median_visual_observation_kind_count": "0",
        }
        assert persisted is not None and persisted.evidence == baseline.evidence
        assert latest is not None and latest.evidence == baseline.evidence
        assert "999" not in str(evidence)
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(CreatorProfileBaseline).where(
                    CreatorProfileBaseline.creator_id.in_([creator_id, foreign_creator_id])
                )
            )
            await session.execute(
                delete(ContentFeatureBaseline).where(
                    ContentFeatureBaseline.content_item_id.in_(content_ids + [foreign_content_id])
                )
            )
            await session.execute(
                delete(ContentItem).where(ContentItem.id.in_(content_ids + [foreign_content_id]))
            )
            await session.execute(
                delete(SocialAccount).where(SocialAccount.id.in_([account_id, foreign_account_id]))
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, foreign_creator_id]))
            )
            await session.commit()
        await engine.dispose()


def account(account_id: UUID, creator_id: UUID, now: datetime) -> SocialAccount:
    return SocialAccount(
        id=account_id,
        creator_id=creator_id,
        platform=SocialPlatform.INSTAGRAM,
        external_account_id=f"profile-feature-{uuid4()}",
        raw_payload={},
        fetched_at=now,
    )


def content(content_id: UUID, account_id: UUID, now: datetime) -> ContentItem:
    return ContentItem(
        id=content_id,
        social_account_id=account_id,
        platform=SocialPlatform.INSTAGRAM,
        external_content_id=f"profile-feature-content-{uuid4()}",
        kind=ContentKind.SHORT_VIDEO,
        caption=None,
        permalink=None,
        published_at=now,
        duration_seconds=None,
        raw_payload={},
        fetched_at=now,
    )


def planning_brief(
    brief_id: UUID, creator_id: UUID, baseline_id: UUID, content_id: UUID, now: datetime
) -> ContentBrief:
    return ContentBrief(
        id=brief_id,
        creator_id=creator_id,
        source_creator_profile_baseline_id=baseline_id,
        published_content_item_id=content_id,
        status=ContentBriefStatus.PUBLISHED.value,
        objective="Objective",
        concept="Concept",
        hook="Hook",
        intended_content_format="short_video",
        created_at=now,
    )


def outcome_snapshot(
    snapshot_id: UUID, creator_id: UUID, brief_id: UUID, content_id: UUID, now: datetime
) -> ContentBriefOutcomeSnapshot:
    return ContentBriefOutcomeSnapshot(
        id=snapshot_id,
        creator_id=creator_id,
        content_brief_id=brief_id,
        published_content_item_id=content_id,
        version=1,
        schema_version="1",
        evidence={"metrics": []},
        created_at=now,
    )


def feature_baseline(
    content_id: UUID, version: int, caption_length: int, now: datetime
) -> ContentFeatureBaseline:
    return ContentFeatureBaseline(
        content_item_id=content_id,
        version=version,
        schema_version="1",
        features={
            "schema_version": "1",
            "caption_present": True,
            "caption_length": caption_length,
            "hashtag_count": 1,
            "mention_count": 1,
            "duration_seconds": "12.500",
            "published_at_present": True,
        },
        created_at=now,
    )


def content_understanding_feature_baseline(
    content_id: UUID,
    value: int,
    *,
    schema_version: str = "2",
    transcript_present: bool,
    visual_present: bool,
    now: datetime,
) -> ContentFeatureBaseline:
    return ContentFeatureBaseline(
        content_item_id=content_id,
        version=1,
        schema_version=schema_version,
        features={
            "schema_version": schema_version,
            "caption_present": False,
            "caption_length": 0,
            "hashtag_count": 0,
            "mention_count": 0,
            "duration_seconds": None,
            "published_at_present": True,
            "transcript_present": transcript_present,
            "transcript_count": value,
            "transcript_character_count_total": value * 10,
            "transcript_non_whitespace_character_count_total": value * 8,
            "transcript_line_count_total": value * 2,
            "transcript_whitespace_delimited_token_count_total": value * 3,
            "visual_evidence_present": visual_present,
            "visual_observation_count": value,
            "visual_contributing_media_asset_count": 1 if visual_present else 0,
            "visual_observation_kind_count": 1 if visual_present else 0,
        },
        created_at=now,
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_concurrent_creator_profile_baseline_builds_allocate_sequential_versions() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    creator_id = uuid4()
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Concurrent baseline creator"))
        await session.commit()
    try:
        first, second = await asyncio.gather(
            BuildCreatorProfileBaseline(
                StaticEvidence(Decimal("12.875")),
                SqlAlchemyCreatorProfileBaselineUnitOfWork(),
            ).execute(creator_id),
            BuildCreatorProfileBaseline(
                StaticEvidence(Decimal("15.875")),
                SqlAlchemyCreatorProfileBaselineUnitOfWork(),
            ).execute(creator_id),
        )
        async with SessionLocal() as session:
            versions = list(
                await session.scalars(
                    select(CreatorProfileBaseline.version)
                    .where(CreatorProfileBaseline.creator_id == creator_id)
                    .order_by(CreatorProfileBaseline.version)
                )
            )

        assert sorted([first.version, second.version]) == [1, 2]
        assert versions == [1, 2]
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(CreatorProfileBaseline).where(
                    CreatorProfileBaseline.creator_id == creator_id
                )
            )
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_creator_profile_v5_persists_bounded_owned_visual_observation_evidence() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    now = datetime(2026, 9, 11, tzinfo=UTC)
    creator_id, foreign_id = uuid4(), uuid4()
    account_id, foreign_account_id = uuid4(), uuid4()
    content_id, foreign_content_id = uuid4(), uuid4()
    asset_ids = [uuid4(), uuid4()]
    foreign_asset_id = uuid4()
    observation_ids = [UUID(int=index + 1_000) for index in range(101)]
    foreign_observation_id = uuid4()
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Visual"),
                Creator(id=foreign_id, display_name="Foreign"),
            ]
        )
        await session.flush()
        session.add_all(
            [account(account_id, creator_id, now), account(foreign_account_id, foreign_id, now)]
        )
        await session.flush()
        session.add_all(
            [
                content(content_id, account_id, now),
                content(foreign_content_id, foreign_account_id, now),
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
        await session.flush()
        session.add_all(
            [
                ContentVisualObservation(
                    id=observation_id,
                    media_asset_id=asset_ids[index % 2],
                    observed_at_ms=index,
                    observation_kind=("cut" if index % 2 else "scene"),
                    observation="creator-authored narrative",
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
        await session.commit()
    try:
        baseline = await BuildCreatorProfileBaseline(
            StaticEvidence(Decimal("12.875")), SqlAlchemyCreatorProfileBaselineUnitOfWork()
        ).execute(creator_id)
        latest = await GetLatestCreatorProfileBaseline(
            SqlAlchemyCreatorProfileBaselineReadRepository()
        ).execute(creator_id)
        async with SessionLocal() as session:
            persisted = await session.get(CreatorProfileBaseline, baseline.id)
        visual = cast(dict[str, object], baseline.evidence["visual_observation_evidence"])
        sources = cast(list[dict[str, object]], visual["newest_sources"])
        selected = sorted(observation_ids, reverse=True)[:100]
        assert baseline.schema_version == "7"
        assert visual["included_observation_count"] == 100
        assert visual["contributing_media_asset_count"] == 2
        assert visual["observation_kind_counts"] == {"cut": 50, "scene": 50}
        assert [source["observation_id"] for source in sources] == [
            str(item) for item in selected[:20]
        ]
        assert sources == [
            {
                "observation_id": str(observation_id),
                "media_asset_id": str(asset_ids[observation_ids.index(observation_id) % 2]),
                "observed_at_ms": observation_ids.index(observation_id),
                "observation_kind": (
                    "cut" if observation_ids.index(observation_id) % 2 else "scene"
                ),
                "sha256": f"{observation_ids.index(observation_id) + 10:064x}",
                "created_at": now.isoformat(),
            }
            for observation_id in selected[:20]
        ]
        assert "creator-authored narrative" not in str(visual)
        assert persisted is not None and persisted.evidence == baseline.evidence
        assert latest is not None and latest.evidence == baseline.evidence
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentVisualObservation).where(
                    ContentVisualObservation.id.in_(observation_ids + [foreign_observation_id])
                )
            )
            await session.execute(
                delete(ContentMediaAsset).where(
                    ContentMediaAsset.id.in_(asset_ids + [foreign_asset_id])
                )
            )
            await session.execute(
                delete(ContentItem).where(ContentItem.id.in_([content_id, foreign_content_id]))
            )
            await session.execute(
                delete(SocialAccount).where(SocialAccount.id.in_([account_id, foreign_account_id]))
            )
            await session.execute(
                delete(CreatorProfileBaseline).where(
                    CreatorProfileBaseline.creator_id.in_([creator_id, foreign_id])
                )
            )
            await session.execute(delete(Creator).where(Creator.id.in_([creator_id, foreign_id])))
            await session.commit()
        await engine.dispose()
