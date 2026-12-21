from datetime import UTC, datetime
from decimal import Decimal
from types import TracebackType
from typing import cast
from uuid import UUID

import pytest

from app.analytics.creator_profile_baselines import (
    CREATOR_PROFILE_BASELINE_SCHEMA_VERSION,
    BuildCreatorProfileBaseline,
    ContentFeatureBaselineEvidence,
    CreatorProfileBaseline,
    CreatorProfileBaselineNotFoundError,
    GetLatestCreatorProfileBaseline,
    OutcomeLearningEvidence,
    OutcomeLearningEvidenceBundle,
    VisualObservationEvidence,
)
from app.analytics.performance_evidence import CreatorMetricEvidence
from app.analytics.strategic_signals import StrategicSignalBuilder, StrategicSignalCode
from app.content.transcripts import ContentTranscript

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
BASELINE_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
NOW = datetime(2026, 9, 8, tzinfo=UTC)


class FakeEvidence:
    async def execute(self, creator_id: UUID) -> tuple[CreatorMetricEvidence, ...]:
        assert creator_id == CREATOR_ID
        return (
            CreatorMetricEvidence(
                metric_name="views",
                minimum_value=Decimal("10.125"),
                median_value=Decimal("11.5"),
                maximum_value=Decimal("12.875"),
                earliest_observed_at=NOW,
                latest_observed_at=NOW,
                contributing_content_count=2,
                observation_count=3,
            ),
        )


class FakeBaselineRepository:
    def __init__(
        self,
        creator_exists: bool = True,
        feature_evidence: tuple[ContentFeatureBaselineEvidence, ...] | None = None,
    ) -> None:
        self.created: list[CreatorProfileBaseline] = []
        self.creator_exists = creator_exists
        self.feature_evidence = feature_evidence
        self.learning_evidence = OutcomeLearningEvidenceBundle(total_count=0, latest=())
        self.transcripts: tuple[ContentTranscript, ...] = ()
        self.visual_observations: tuple[VisualObservationEvidence, ...] = ()

    async def lock_creator(self, creator_id: UUID) -> bool:
        assert creator_id == CREATOR_ID
        return self.creator_exists

    async def next_version(self, creator_id: UUID) -> int:
        assert creator_id == CREATOR_ID
        return len(self.created) + 1

    async def latest_content_feature_evidence(
        self, creator_id: UUID
    ) -> tuple[ContentFeatureBaselineEvidence, ...]:
        assert creator_id == CREATOR_ID
        return (
            self.feature_evidence
            if self.feature_evidence is not None
            else (
                ContentFeatureBaselineEvidence(
                    content_item_id=UUID("7c704ece-a701-4c40-b3a4-537b40356ee8"),
                    baseline_id=UUID("d52003a6-655a-4ddb-aac8-e6cb2aee586d"),
                    version=2,
                    schema_version="1",
                    caption_present=False,
                    caption_length=0,
                    hashtag_count=0,
                    mention_count=0,
                    duration_present=False,
                    published_at_present=False,
                ),
                ContentFeatureBaselineEvidence(
                    content_item_id=UUID("1b2d861e-25c5-4f37-87db-2441b3552f80"),
                    baseline_id=UUID("aec2a370-ae7a-4552-9272-2d17ad1b513a"),
                    version=1,
                    schema_version="1",
                    caption_present=True,
                    caption_length=12,
                    hashtag_count=2,
                    mention_count=1,
                    duration_present=True,
                    published_at_present=True,
                ),
            )
        )

    async def owned_content_item_count(self, creator_id: UUID) -> int:
        assert creator_id == CREATOR_ID
        return 2

    async def outcome_learning_evidence(self, creator_id: UUID) -> OutcomeLearningEvidenceBundle:
        assert creator_id == CREATOR_ID
        return self.learning_evidence

    async def transcripts_for_creator(self, creator_id: UUID) -> tuple[ContentTranscript, ...]:
        assert creator_id == CREATOR_ID
        return self.transcripts

    async def visual_observations_for_creator(
        self, creator_id: UUID
    ) -> tuple[VisualObservationEvidence, ...]:
        assert creator_id == CREATOR_ID
        return self.visual_observations

    async def create(
        self,
        creator_id: UUID,
        version: int,
        schema_version: str,
        evidence: dict[str, object],
    ) -> CreatorProfileBaseline:
        baseline = CreatorProfileBaseline(
            id=BASELINE_ID,
            creator_id=creator_id,
            version=version,
            schema_version=schema_version,
            evidence=evidence,
            created_at=NOW,
        )
        self.created.append(baseline)
        return baseline

    async def latest(self, creator_id: UUID) -> CreatorProfileBaseline | None:
        assert creator_id == CREATOR_ID
        return self.created[-1] if self.created else None


class FakeBaselineUnitOfWork:
    def __init__(
        self,
        creator_exists: bool = True,
        feature_evidence: tuple[ContentFeatureBaselineEvidence, ...] | None = None,
    ) -> None:
        self.creator_profile_baselines = FakeBaselineRepository(creator_exists, feature_evidence)
        self.committed = False

    async def __aenter__(self) -> "FakeBaselineUnitOfWork":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True


def content_understanding_feature(
    content_item_id: UUID,
    *,
    schema_version: str = "2",
    transcript_present: bool,
    transcript_count: int,
    character_count: int,
    non_whitespace_character_count: int,
    line_count: int,
    token_count: int,
    visual_present: bool,
    observation_count: int,
    media_asset_count: int,
    kind_count: int,
) -> ContentFeatureBaselineEvidence:
    return ContentFeatureBaselineEvidence(
        content_item_id=content_item_id,
        baseline_id=UUID(int=content_item_id.int + 1000),
        version=1,
        schema_version=schema_version,
        caption_present=False,
        caption_length=0,
        hashtag_count=0,
        mention_count=0,
        duration_present=False,
        published_at_present=False,
        transcript_present=transcript_present,
        transcript_count=transcript_count,
        transcript_character_count_total=character_count,
        transcript_non_whitespace_character_count_total=non_whitespace_character_count,
        transcript_line_count_total=line_count,
        transcript_whitespace_delimited_token_count_total=token_count,
        visual_evidence_present=visual_present,
        visual_observation_count=observation_count,
        visual_contributing_media_asset_count=media_asset_count,
        visual_observation_kind_count=kind_count,
    )


@pytest.mark.asyncio
async def test_build_creator_profile_baseline_persists_versioned_deterministic_evidence() -> None:
    unit_of_work = FakeBaselineUnitOfWork()
    service = BuildCreatorProfileBaseline(FakeEvidence(), unit_of_work)

    baseline = await service.execute(CREATOR_ID)

    assert unit_of_work.committed
    assert baseline.version == 1
    assert baseline.schema_version == CREATOR_PROFILE_BASELINE_SCHEMA_VERSION
    assert baseline.evidence == {
        "schema_version": "7",
        "metric_distributions": [
            {
                "metric_name": "views",
                "minimum_value": "10.125",
                "median_value": "11.5",
                "maximum_value": "12.875",
                "earliest_observed_at": NOW.isoformat(),
                "latest_observed_at": NOW.isoformat(),
                "contributing_content_count": 2,
                "observation_count": 3,
            }
        ],
        "content_feature_evidence": {
            "content_items_covered": 2,
            "caption_present_content_count": 1,
            "caption_characters_total": 12,
            "hashtag_total": 2,
            "mention_total": 1,
            "duration_present_content_count": 1,
            "published_at_present_content_count": 1,
            "sources": [
                {
                    "content_item_id": "1b2d861e-25c5-4f37-87db-2441b3552f80",
                    "baseline_id": "aec2a370-ae7a-4552-9272-2d17ad1b513a",
                    "version": 1,
                    "schema_version": "1",
                },
                {
                    "content_item_id": "7c704ece-a701-4c40-b3a4-537b40356ee8",
                    "baseline_id": "d52003a6-655a-4ddb-aac8-e6cb2aee586d",
                    "version": 2,
                    "schema_version": "1",
                },
            ],
        },
        "content_understanding_evidence": {
            "creator_owned_content_item_count": 2,
            "content_items_with_feature_baseline_count": 2,
            "content_items_with_schema_v2_feature_evidence_count": 0,
            "content_items_considered_count": 0,
            "transcript_evidence_content_count": 0,
            "transcript_evidence_content_ratio": None,
            "visual_evidence_content_count": 0,
            "visual_evidence_content_ratio": None,
            "median_transcript_count": None,
            "median_transcript_character_count_total": None,
            "median_transcript_non_whitespace_character_count_total": None,
            "median_transcript_line_count_total": None,
            "median_transcript_whitespace_delimited_token_count_total": None,
            "median_visual_observation_count": None,
            "median_visual_contributing_media_asset_count": None,
            "median_visual_observation_kind_count": None,
        },
        "outcome_learning_evidence": {"total_count": 0, "latest": []},
        "transcript_evidence": {
            "included_transcript_count": 0,
            "character_count_total": 0,
            "non_whitespace_character_count_total": 0,
            "line_count_total": 0,
            "whitespace_delimited_token_count_total": 0,
            "newest_sources": [],
        },
        "visual_observation_evidence": {
            "included_observation_count": 0,
            "contributing_media_asset_count": 0,
            "observation_kind_counts": {},
            "newest_sources": [],
        },
    }
    assert "metrics" not in baseline.evidence


@pytest.mark.asyncio
async def test_latest_creator_profile_baseline_is_absent_until_persisted() -> None:
    repository = FakeBaselineRepository()

    assert await GetLatestCreatorProfileBaseline(repository).execute(CREATOR_ID) is None


@pytest.mark.asyncio
async def test_latest_creator_profile_baseline_returns_existing_v1_artifact_unchanged() -> None:
    repository = FakeBaselineRepository()
    repository.created.append(
        CreatorProfileBaseline(
            id=BASELINE_ID,
            creator_id=CREATOR_ID,
            version=1,
            schema_version="1",
            evidence={"schema_version": "1", "metrics": []},
            created_at=NOW,
        )
    )

    baseline = await GetLatestCreatorProfileBaseline(repository).execute(CREATOR_ID)

    assert baseline is not None
    assert baseline.schema_version == "1"
    assert baseline.evidence == {"schema_version": "1", "metrics": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("schema_version", ["2", "3", "4", "5", "6"])
async def test_latest_creator_profile_baseline_preserves_existing_schema_evidence(
    schema_version: str,
) -> None:
    repository = FakeBaselineRepository()
    evidence: dict[str, object] = {
        "schema_version": schema_version,
        "metrics": [],
        "legacy": True,
    }
    repository.created.append(
        CreatorProfileBaseline(
            id=BASELINE_ID,
            creator_id=CREATOR_ID,
            version=1,
            schema_version=schema_version,
            evidence=evidence,
            created_at=NOW,
        )
    )

    baseline = await GetLatestCreatorProfileBaseline(repository).execute(CREATOR_ID)

    assert baseline is not None
    assert baseline.schema_version == schema_version
    assert baseline.evidence == evidence


@pytest.mark.asyncio
async def test_build_creator_profile_baseline_rejects_missing_creator_before_evidence() -> None:
    unit_of_work = FakeBaselineUnitOfWork(creator_exists=False)
    service = BuildCreatorProfileBaseline(FakeEvidence(), unit_of_work)

    with pytest.raises(CreatorProfileBaselineNotFoundError):
        await service.execute(CREATOR_ID)

    assert not unit_of_work.committed
    assert unit_of_work.creator_profile_baselines.created == []


@pytest.mark.asyncio
async def test_build_creator_profile_baseline_uses_empty_feature_coverage_when_none_exist() -> None:
    unit_of_work = FakeBaselineUnitOfWork(feature_evidence=())

    baseline = await BuildCreatorProfileBaseline(FakeEvidence(), unit_of_work).execute(CREATOR_ID)

    assert baseline.evidence["content_feature_evidence"] == {
        "content_items_covered": 0,
        "caption_present_content_count": 0,
        "caption_characters_total": 0,
        "hashtag_total": 0,
        "mention_total": 0,
        "duration_present_content_count": 0,
        "published_at_present_content_count": 0,
        "sources": [],
    }
    assert baseline.evidence["content_understanding_evidence"] == {
        "creator_owned_content_item_count": 2,
        "content_items_with_feature_baseline_count": 0,
        "content_items_with_schema_v2_feature_evidence_count": 0,
        "content_items_considered_count": 0,
        "transcript_evidence_content_count": 0,
        "transcript_evidence_content_ratio": None,
        "visual_evidence_content_count": 0,
        "visual_evidence_content_ratio": None,
        "median_transcript_count": None,
        "median_transcript_character_count_total": None,
        "median_transcript_non_whitespace_character_count_total": None,
        "median_transcript_line_count_total": None,
        "median_transcript_whitespace_delimited_token_count_total": None,
        "median_visual_observation_count": None,
        "median_visual_contributing_media_asset_count": None,
        "median_visual_observation_kind_count": None,
    }


@pytest.mark.asyncio
async def test_build_creator_profile_baseline_aggregates_bounded_schema_v2_content_features(
) -> None:
    first_id = UUID("00000000-0000-0000-0000-000000000001")
    second_id = UUID("00000000-0000-0000-0000-000000000002")
    unit_of_work = FakeBaselineUnitOfWork(
        feature_evidence=(
            content_understanding_feature(
                second_id,
                transcript_present=False,
                transcript_count=0,
                character_count=0,
                non_whitespace_character_count=0,
                line_count=0,
                token_count=0,
                visual_present=True,
                observation_count=4,
                media_asset_count=2,
                kind_count=2,
            ),
            content_understanding_feature(
                first_id,
                transcript_present=True,
                transcript_count=2,
                character_count=10,
                non_whitespace_character_count=8,
                line_count=3,
                token_count=4,
                visual_present=False,
                observation_count=0,
                media_asset_count=0,
                kind_count=0,
            ),
        )
    )

    baseline = await BuildCreatorProfileBaseline(FakeEvidence(), unit_of_work).execute(CREATOR_ID)

    assert baseline.schema_version == "7"
    assert baseline.evidence["content_understanding_evidence"] == {
        "creator_owned_content_item_count": 2,
        "content_items_with_feature_baseline_count": 2,
        "content_items_with_schema_v2_feature_evidence_count": 2,
        "content_items_considered_count": 2,
        "transcript_evidence_content_count": 1,
        "transcript_evidence_content_ratio": "0.5",
        "visual_evidence_content_count": 1,
        "visual_evidence_content_ratio": "0.5",
        "median_transcript_count": "1",
        "median_transcript_character_count_total": "5",
        "median_transcript_non_whitespace_character_count_total": "4",
        "median_transcript_line_count_total": "1.5",
        "median_transcript_whitespace_delimited_token_count_total": "2",
        "median_visual_observation_count": "2",
        "median_visual_contributing_media_asset_count": "1",
        "median_visual_observation_kind_count": "1",
    }


@pytest.mark.asyncio
async def test_build_creator_profile_baseline_aggregates_v2_and_v3_compatible_features_only(
) -> None:
    unit_of_work = FakeBaselineUnitOfWork(
        feature_evidence=(
            content_understanding_feature(
                UUID(int=1),
                schema_version="2",
                transcript_present=True,
                transcript_count=1,
                character_count=10,
                non_whitespace_character_count=8,
                line_count=2,
                token_count=3,
                visual_present=False,
                observation_count=0,
                media_asset_count=0,
                kind_count=0,
            ),
            content_understanding_feature(
                UUID(int=2),
                schema_version="3",
                transcript_present=False,
                transcript_count=0,
                character_count=0,
                non_whitespace_character_count=0,
                line_count=0,
                token_count=0,
                visual_present=True,
                observation_count=4,
                media_asset_count=2,
                kind_count=2,
            ),
            content_understanding_feature(
                UUID(int=3),
                schema_version="4",
                transcript_present=True,
                transcript_count=99,
                character_count=99,
                non_whitespace_character_count=99,
                line_count=99,
                token_count=99,
                visual_present=True,
                observation_count=99,
                media_asset_count=99,
                kind_count=99,
            ),
            content_understanding_feature(
                UUID(int=4),
                schema_version="1",
                transcript_present=True,
                transcript_count=99,
                character_count=99,
                non_whitespace_character_count=99,
                line_count=99,
                token_count=99,
                visual_present=True,
                observation_count=99,
                media_asset_count=99,
                kind_count=99,
            ),
        )
    )

    baseline = await BuildCreatorProfileBaseline(FakeEvidence(), unit_of_work).execute(CREATOR_ID)
    evidence = cast(dict[str, object], baseline.evidence["content_understanding_evidence"])

    assert evidence["content_items_with_schema_v2_feature_evidence_count"] == 1
    assert evidence["content_items_considered_count"] == 2
    assert evidence["transcript_evidence_content_count"] == 1
    assert evidence["visual_evidence_content_count"] == 1
    assert evidence["median_transcript_count"] == "0.5"
    assert evidence["median_visual_observation_count"] == "2"


@pytest.mark.asyncio
async def test_creator_profile_v6_uses_only_v3_features_for_compatible_signals() -> None:
    unit_of_work = FakeBaselineUnitOfWork(
        feature_evidence=(
            content_understanding_feature(
                UUID(int=1),
                schema_version="3",
                transcript_present=True,
                transcript_count=2,
                character_count=20,
                non_whitespace_character_count=16,
                line_count=4,
                token_count=6,
                visual_present=True,
                observation_count=3,
                media_asset_count=1,
                kind_count=2,
            ),
        )
    )

    baseline = await BuildCreatorProfileBaseline(FakeEvidence(), unit_of_work).execute(CREATOR_ID)
    evidence = cast(dict[str, object], baseline.evidence["content_understanding_evidence"])
    signals = StrategicSignalBuilder().build(baseline)

    assert evidence["content_items_with_schema_v2_feature_evidence_count"] == 0
    assert evidence["transcript_evidence_content_ratio"] == "1"
    assert evidence["visual_evidence_content_ratio"] == "1"
    assert {item.code for item in signals} >= {
        StrategicSignalCode.TRANSCRIPT_EVIDENCE_COVERAGE,
        StrategicSignalCode.VISUAL_EVIDENCE_COVERAGE,
    }


@pytest.mark.asyncio
async def test_build_creator_profile_baseline_caps_content_understanding_feature_selection(
) -> None:
    unit_of_work = FakeBaselineUnitOfWork(
        feature_evidence=tuple(
            content_understanding_feature(
                UUID(int=index + 1),
                transcript_present=True,
                transcript_count=index,
                character_count=index,
                non_whitespace_character_count=index,
                line_count=index,
                token_count=index,
                visual_present=True,
                observation_count=index,
                media_asset_count=1,
                kind_count=1,
            )
            for index in range(101)
        )
    )

    baseline = await BuildCreatorProfileBaseline(FakeEvidence(), unit_of_work).execute(CREATOR_ID)
    evidence = cast(dict[str, object], baseline.evidence["content_understanding_evidence"])

    assert evidence["content_items_with_schema_v2_feature_evidence_count"] == 101
    assert evidence["content_items_considered_count"] == 100
    assert evidence["median_transcript_count"] == "49.5"


@pytest.mark.asyncio
async def test_build_creator_profile_baseline_bounds_and_orders_owned_learning_evidence() -> None:
    unit_of_work = FakeBaselineUnitOfWork()
    newer_id = UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    older_id = UUID("11111111-1111-1111-1111-111111111111")
    unit_of_work.creator_profile_baselines.learning_evidence = OutcomeLearningEvidenceBundle(
        total_count=21,
        latest=(
            OutcomeLearningEvidence(
                id=newer_id,
                content_brief_id=UUID("7c704ece-a701-4c40-b3a4-537b40356ee8"),
                outcome_snapshot_id=UUID("d52003a6-655a-4ddb-aac8-e6cb2aee586d"),
                what_worked="Keep the hook concise.",
                what_to_change="Show the outcome earlier.",
                created_at=NOW,
            ),
            OutcomeLearningEvidence(
                id=older_id,
                content_brief_id=UUID("1b2d861e-25c5-4f37-87db-2441b3552f80"),
                outcome_snapshot_id=UUID("aec2a370-ae7a-4552-9272-2d17ad1b513a"),
                what_worked="Use a concrete example.",
                what_to_change="Tighten the ending.",
                created_at=NOW,
            ),
        ),
    )

    baseline = await BuildCreatorProfileBaseline(FakeEvidence(), unit_of_work).execute(CREATOR_ID)

    assert baseline.evidence["outcome_learning_evidence"] == {
        "total_count": 21,
        "latest": [
            {
                "learning_id": str(newer_id),
                "content_brief_id": "7c704ece-a701-4c40-b3a4-537b40356ee8",
                "outcome_snapshot_id": "d52003a6-655a-4ddb-aac8-e6cb2aee586d",
                "what_worked": "Keep the hook concise.",
                "what_to_change": "Show the outcome earlier.",
                "created_at": NOW.isoformat(),
            },
            {
                "learning_id": str(older_id),
                "content_brief_id": "1b2d861e-25c5-4f37-87db-2441b3552f80",
                "outcome_snapshot_id": "aec2a370-ae7a-4552-9272-2d17ad1b513a",
                "what_worked": "Use a concrete example.",
                "what_to_change": "Tighten the ending.",
                "created_at": NOW.isoformat(),
            },
        ],
    }


@pytest.mark.asyncio
async def test_build_creator_profile_baseline_uses_deterministic_transcript_evidence() -> None:
    unit_of_work = FakeBaselineUnitOfWork()
    newer_id = UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    older_id = UUID("11111111-1111-1111-1111-111111111111")
    unit_of_work.creator_profile_baselines.transcripts = (
        ContentTranscript(
            id=newer_id,
            media_asset_id=UUID("7c704ece-a701-4c40-b3a4-537b40356ee8"),
            language="ru",
            text="""Hi
мир""",
            sha256="a" * 64,
            created_at=NOW,
        ),
        ContentTranscript(
            id=older_id,
            media_asset_id=UUID("1b2d861e-25c5-4f37-87db-2441b3552f80"),
            language="en",
            text="two  words",
            sha256="b" * 64,
            created_at=NOW,
        ),
    )

    baseline = await BuildCreatorProfileBaseline(FakeEvidence(), unit_of_work).execute(CREATOR_ID)

    assert baseline.evidence["transcript_evidence"] == {
        "included_transcript_count": 2,
        "character_count_total": 16,
        "non_whitespace_character_count_total": 13,
        "line_count_total": 3,
        "whitespace_delimited_token_count_total": 4,
        "newest_sources": [
            {
                "transcript_id": str(newer_id),
                "media_asset_id": "7c704ece-a701-4c40-b3a4-537b40356ee8",
                "language": "ru",
                "sha256": "a" * 64,
                "created_at": NOW.isoformat(),
            },
            {
                "transcript_id": str(older_id),
                "media_asset_id": "1b2d861e-25c5-4f37-87db-2441b3552f80",
                "language": "en",
                "sha256": "b" * 64,
                "created_at": NOW.isoformat(),
            },
        ],
    }


@pytest.mark.asyncio
async def test_build_creator_profile_baseline_caps_transcript_source_references() -> None:
    unit_of_work = FakeBaselineUnitOfWork()
    unit_of_work.creator_profile_baselines.transcripts = tuple(
        ContentTranscript(
            id=UUID(int=index + 1),
            media_asset_id=UUID(int=index + 101),
            language="en",
            text="text",
            sha256=f"{index:064x}",
            created_at=NOW,
        )
        for index in range(21)
    )

    baseline = await BuildCreatorProfileBaseline(FakeEvidence(), unit_of_work).execute(CREATOR_ID)
    transcript_evidence = baseline.evidence["transcript_evidence"]

    assert isinstance(transcript_evidence, dict)
    assert transcript_evidence["included_transcript_count"] == 21
    sources = cast(list[dict[str, object]], transcript_evidence["newest_sources"])
    assert len(sources) == 20
    assert sources[0]["transcript_id"] == str(UUID(int=1))
    assert sources[-1]["transcript_id"] == str(UUID(int=20))


@pytest.mark.asyncio
async def test_build_creator_profile_baseline_aggregates_safe_visual_observations() -> None:
    unit_of_work = FakeBaselineUnitOfWork()
    newer_id = UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    older_id = UUID("11111111-1111-1111-1111-111111111111")
    unit_of_work.creator_profile_baselines.visual_observations = (
        VisualObservationEvidence(
            newer_id,
            UUID(int=2),
            20,
            "scene",
            "a" * 64,
            NOW,
        ),
        VisualObservationEvidence(
            older_id,
            UUID(int=1),
            10,
            "cut",
            "b" * 64,
            NOW,
        ),
    )

    baseline = await BuildCreatorProfileBaseline(FakeEvidence(), unit_of_work).execute(CREATOR_ID)
    evidence = cast(dict[str, object], baseline.evidence["visual_observation_evidence"])

    assert baseline.schema_version == "7"
    assert evidence == {
        "included_observation_count": 2,
        "contributing_media_asset_count": 2,
        "observation_kind_counts": {"cut": 1, "scene": 1},
        "newest_sources": [
            {
                "observation_id": str(newer_id),
                "media_asset_id": str(UUID(int=2)),
                "observed_at_ms": 20,
                "observation_kind": "scene",
                "sha256": "a" * 64,
                "created_at": NOW.isoformat(),
            },
            {
                "observation_id": str(older_id),
                "media_asset_id": str(UUID(int=1)),
                "observed_at_ms": 10,
                "observation_kind": "cut",
                "sha256": "b" * 64,
                "created_at": NOW.isoformat(),
            },
        ],
    }
    assert "creator-authored narrative" not in str(evidence)


@pytest.mark.asyncio
async def test_build_creator_profile_baseline_caps_visual_observation_evidence() -> None:
    unit_of_work = FakeBaselineUnitOfWork()
    unit_of_work.creator_profile_baselines.visual_observations = tuple(
        VisualObservationEvidence(
            id=UUID(int=index + 1),
            media_asset_id=UUID(int=(index % 2) + 1),
            observed_at_ms=index,
            observation_kind="scene",
            sha256=f"{index:064x}",
            created_at=NOW,
        )
        for index in range(101)
    )

    baseline = await BuildCreatorProfileBaseline(FakeEvidence(), unit_of_work).execute(CREATOR_ID)
    evidence = cast(dict[str, object], baseline.evidence["visual_observation_evidence"])
    sources = cast(list[dict[str, object]], evidence["newest_sources"])

    assert evidence["included_observation_count"] == 100
    assert evidence["contributing_media_asset_count"] == 2
    assert evidence["observation_kind_counts"] == {"scene": 100}
    assert len(sources) == 20
    assert sources[0]["observation_id"] == str(UUID(int=1))
    assert sources[-1]["observation_id"] == str(UUID(int=20))
