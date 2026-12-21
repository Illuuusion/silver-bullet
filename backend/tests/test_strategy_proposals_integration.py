from datetime import UTC, datetime
from decimal import Decimal
from os import environ
from typing import cast
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import delete, select, text

from app.analytics.creator_feature_performance_patterns import (
    CREATOR_FEATURE_PERFORMANCE_ANALYSIS_VERSION,
    FeaturePerformancePattern,
    PatternGroup,
    feature_performance_evidence,
)
from app.content.models import ContentItem, ContentKind
from app.creators.models import Creator, CreatorFeaturePerformancePattern, CreatorProfileBaseline
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.strategy_proposal_uow import (
    SqlAlchemyCreatorStrategyProposalUnitOfWork,
)
from app.infrastructure.persistence.strategy_proposals import (
    SqlAlchemyCreatorStrategyProposalDetailReadRepository,
    SqlAlchemyCreatorStrategyProposalReadRepository,
)
from app.planning.models import (
    ContentBrief,
    ContentBriefOutcomeLearning,
    ContentBriefOutcomeSnapshot,
    CreatorStrategyProposal,
)
from app.planning.strategy_drafts import (
    StrategyDraftEvidenceRole,
    build_generation_request,
)
from app.planning.strategy_proposals import (
    CreateCreatorStrategyProposal,
    CreateCreatorStrategyProposalInput,
    CreatorStrategyProposalNotFoundError,
    GetCreatorStrategyProposalDetail,
    ListCreatorStrategyProposals,
    StrategyProposalEvidence,
)
from app.social.models import SocialAccount, SocialPlatform
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import (
    isolated_migration_db as isolated_migration_db,
)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_strategy_proposals_are_owned_nullable_and_deterministically_ordered() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 9, tzinfo=UTC)
    tied_created_at = datetime(2030, 1, 1, tzinfo=UTC)
    creator_id, foreign_creator_id = uuid4(), uuid4()
    baseline_id, foreign_baseline_id = uuid4(), uuid4()
    account_id, content_id = uuid4(), uuid4()
    brief_id, snapshot_id = uuid4(), uuid4()
    learning_id, foreign_learning_id = uuid4(), uuid4()
    older_id = UUID("11111111-1111-1111-1111-111111111111")
    newer_id = UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    inconsistent_baseline_id, inconsistent_learning_id = uuid4(), uuid4()
    created_ids: list[UUID] = []

    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Strategy creator"),
                Creator(id=foreign_creator_id, display_name="Foreign strategy creator"),
                CreatorProfileBaseline(
                    id=baseline_id,
                    creator_id=creator_id,
                    version=1,
                    schema_version="3",
                    evidence={},
                ),
                CreatorProfileBaseline(
                    id=foreign_baseline_id,
                    creator_id=foreign_creator_id,
                    version=1,
                    schema_version="3",
                    evidence={},
                ),
                SocialAccount(
                    id=account_id,
                    creator_id=creator_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=str(account_id),
                    raw_payload={},
                    fetched_at=now,
                ),
            ]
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
        session.add_all(
            [
                ContentBrief(
                    id=brief_id,
                    creator_id=creator_id,
                    source_creator_profile_baseline_id=baseline_id,
                    objective="Source",
                    concept="Source",
                    hook="Source",
                    intended_content_format="short_video",
                    created_at=now,
                ),
                ContentBriefOutcomeSnapshot(
                    id=snapshot_id,
                    creator_id=creator_id,
                    content_brief_id=brief_id,
                    published_content_item_id=content_id,
                    version=1,
                    schema_version="1",
                    evidence={"metrics": []},
                    created_at=now,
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
                    what_worked="Specific opening",
                    what_to_change="Show result first",
                    created_at=now,
                ),
                ContentBriefOutcomeLearning(
                    id=foreign_learning_id,
                    creator_id=foreign_creator_id,
                    content_brief_id=brief_id,
                    outcome_snapshot_id=snapshot_id,
                    what_worked="Foreign",
                    what_to_change="Foreign",
                    created_at=now,
                ),
            ]
        )
        await session.commit()

    try:
        create = CreateCreatorStrategyProposal(SqlAlchemyCreatorStrategyProposalUnitOfWork())
        reader = ListCreatorStrategyProposals(SqlAlchemyCreatorStrategyProposalReadRepository())
        detail_reader = GetCreatorStrategyProposalDetail(
            SqlAlchemyCreatorStrategyProposalDetailReadRepository()
        )

        assert await reader.execute(creator_id) == ()
        baseline_only = await create.execute(creator_id, input_data(baseline_id))
        owned_learning = await create.execute(creator_id, input_data(baseline_id, learning_id))
        created_ids.extend([baseline_only.id, owned_learning.id])
        assert baseline_only.source_outcome_learning_id is None
        assert owned_learning.source_outcome_learning_id == learning_id
        assert (
            await detail_reader.execute(creator_id, baseline_only.id)
        ).source_outcome_learning is None
        learning_detail = await detail_reader.execute(creator_id, owned_learning.id)
        assert learning_detail.source_outcome_learning is not None
        assert learning_detail.source_outcome_learning.id == learning_id
        with pytest.raises(CreatorStrategyProposalNotFoundError):
            await detail_reader.execute(foreign_creator_id, baseline_only.id)

        with pytest.raises(CreatorStrategyProposalNotFoundError):
            await create.execute(creator_id, input_data(foreign_baseline_id))
        with pytest.raises(CreatorStrategyProposalNotFoundError):
            await create.execute(creator_id, input_data(baseline_id, foreign_learning_id))

        async with SessionLocal() as session:
            session.add_all(
                [
                    proposal(older_id, creator_id, baseline_id, tied_created_at, "Older"),
                    proposal(newer_id, creator_id, baseline_id, tied_created_at, "Newer"),
                ]
            )
            await session.commit()
        created_ids.extend([older_id, newer_id])

        async with SessionLocal() as session:
            session.add_all(
                [
                    proposal(
                        inconsistent_baseline_id,
                        creator_id,
                        foreign_baseline_id,
                        now,
                        "Inconsistent baseline",
                    ),
                    CreatorStrategyProposal(
                        id=inconsistent_learning_id,
                        creator_id=creator_id,
                        source_creator_profile_baseline_id=baseline_id,
                        source_outcome_learning_id=foreign_learning_id,
                        hypothesis="Inconsistent learning",
                        recommended_action="Act",
                        created_at=now,
                    ),
                ]
            )
            await session.commit()
        created_ids.extend([inconsistent_baseline_id, inconsistent_learning_id])
        assert (
            await SqlAlchemyCreatorStrategyProposalDetailReadRepository().get_for_creator(
                creator_id, inconsistent_baseline_id
            )
            is None
        )
        assert (
            await SqlAlchemyCreatorStrategyProposalDetailReadRepository().get_for_creator(
                creator_id, inconsistent_learning_id
            )
            is None
        )

        assert [item.id for item in await reader.execute(creator_id, 2)] == [newer_id, older_id]
        assert await reader.execute(foreign_creator_id) == ()
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(CreatorStrategyProposal).where(CreatorStrategyProposal.id.in_(created_ids))
            )
            await session.execute(
                delete(ContentBriefOutcomeLearning).where(
                    ContentBriefOutcomeLearning.id.in_([learning_id, foreign_learning_id])
                )
            )
            await session.execute(
                delete(ContentBriefOutcomeSnapshot).where(
                    ContentBriefOutcomeSnapshot.id == snapshot_id
                )
            )
            await session.execute(delete(ContentBrief).where(ContentBrief.id == brief_id))
            await session.execute(delete(ContentItem).where(ContentItem.id == content_id))
            await session.execute(delete(SocialAccount).where(SocialAccount.id == account_id))
            await session.execute(
                delete(CreatorProfileBaseline).where(
                    CreatorProfileBaseline.id.in_([baseline_id, foreign_baseline_id])
                )
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, foreign_creator_id]))
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_strategy_proposal_evidence_is_typed_immutable_and_legacy_compatible() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 10, tzinfo=UTC)
    creator_id, foreign_creator_id = uuid4(), uuid4()
    baseline_id, later_baseline_id, foreign_baseline_id = uuid4(), uuid4(), uuid4()
    legacy_id = uuid4()
    profile_evidence = source_profile_evidence()
    expected = expected_proposal_evidence(baseline_id, now)
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Evidence strategy creator"),
                Creator(id=foreign_creator_id, display_name="Foreign evidence creator"),
                CreatorProfileBaseline(
                    id=baseline_id,
                    creator_id=creator_id,
                    version=1,
                    schema_version="6",
                    evidence=profile_evidence,
                    created_at=now,
                ),
                CreatorProfileBaseline(
                    id=foreign_baseline_id,
                    creator_id=foreign_creator_id,
                    version=1,
                    schema_version="6",
                    evidence=profile_evidence,
                    created_at=now,
                ),
                CreatorStrategyProposal(
                    id=legacy_id,
                    creator_id=creator_id,
                    source_creator_profile_baseline_id=baseline_id,
                    hypothesis="Legacy hypothesis",
                    recommended_action="Legacy action",
                    evidence=None,
                    created_at=now,
                ),
            ]
        )
        await session.commit()

    try:
        create = CreateCreatorStrategyProposal(SqlAlchemyCreatorStrategyProposalUnitOfWork())
        reader = ListCreatorStrategyProposals(SqlAlchemyCreatorStrategyProposalReadRepository())
        proposal = await create.execute(creator_id, input_data(baseline_id))

        async with SessionLocal() as session:
            persisted = await session.scalar(
                select(CreatorStrategyProposal).where(CreatorStrategyProposal.id == proposal.id)
            )
            assert persisted is not None
            assert persisted.evidence == expected
            session.add(
                CreatorProfileBaseline(
                    id=later_baseline_id,
                    creator_id=creator_id,
                    version=2,
                    schema_version="6",
                    evidence={**profile_evidence, "metrics": []},
                    created_at=now,
                )
            )
            await session.commit()

        listed = await reader.execute(creator_id)
        reconstructed = next(item for item in listed if item.id == proposal.id)
        legacy = next(item for item in listed if item.id == legacy_id)
        assert reconstructed.evidence == StrategyProposalEvidence.model_validate(expected)
        assert reconstructed.evidence is not None
        assert _serialized_evidence(reconstructed.evidence) == expected
        assert legacy.evidence is None
        assert await reader.execute(foreign_creator_id) == ()
        with pytest.raises(CreatorStrategyProposalNotFoundError):
            await create.execute(creator_id, input_data(foreign_baseline_id))

        async with SessionLocal() as session:
            unchanged = await session.scalar(
                select(CreatorStrategyProposal.evidence).where(
                    CreatorStrategyProposal.id == proposal.id
                )
            )
        assert unchanged == expected
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(CreatorStrategyProposal).where(
                    CreatorStrategyProposal.creator_id.in_([creator_id, foreign_creator_id])
                )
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
async def test_strategy_proposal_evidence_migration_round_trip_restores_head(
    isolated_migration_db: MigrationDatabase,
) -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    db = isolated_migration_db
    await db.engine.dispose()
    try:
        with migration_url(db.url):
            command.downgrade(alembic_config(), "0019_content_visual_observation")
            command.upgrade(alembic_config(), "0020_strategy_proposal_evidence")
        async with db.sessions() as session:
            exists = await session.scalar(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'creator_strategy_proposals' "
                    "AND column_name = 'evidence'"
                )
            )
        assert exists == "evidence"
        with migration_url(db.url):
            command.downgrade(alembic_config(), "0019_content_visual_observation")
        async with db.sessions() as session:
            removed = await session.scalar(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'creator_strategy_proposals' "
                    "AND column_name = 'evidence'"
                )
            )
        assert removed is None
    finally:
        with migration_url(db.url):
            command.upgrade(alembic_config(), "head")
        await db.engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_strategy_proposal_captures_latest_compatible_feature_performance_signal() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 13, tzinfo=UTC)
    creator_id, baseline_id, pattern_id = uuid4(), uuid4(), uuid4()
    group_a_ids = (uuid4(), uuid4())
    group_b_ids = (uuid4(), uuid4())
    pattern = FeaturePerformancePattern(
        feature_name="duration_ms",
        feature_schema_versions=("3",),
        metric_name="views",
        grouping="median_split",
        feature_median=Decimal("15000"),
        group_a=PatternGroup("lower_than_median", 2, Decimal("100"), group_a_ids),
        group_b=PatternGroup("at_or_above_median", 2, Decimal("130"), group_b_ids),
        status="usable",
        absolute_difference=Decimal("30"),
        relative_difference=Decimal("0.30"),
        direction="group_b_higher",
    )
    second_pattern = FeaturePerformancePattern(
        feature_name="cuts_per_minute",
        feature_schema_versions=("3",),
        metric_name="reach",
        grouping="median_split",
        feature_median=Decimal("12"),
        group_a=PatternGroup("lower_than_median", 2, Decimal("110"), group_a_ids),
        group_b=PatternGroup("at_or_above_median", 2, Decimal("140"), group_b_ids),
        status="usable",
        absolute_difference=Decimal("30"),
        relative_difference=Decimal("0.27"),
        direction="group_b_higher",
    )
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Promoted pattern creator"))
        session.add(
            CreatorProfileBaseline(
                id=baseline_id,
                creator_id=creator_id,
                version=1,
                schema_version="7",
                evidence={
                    "schema_version": "7",
                    "metric_distributions": [
                        {
                            "metric_name": "views",
                            "minimum_value": "100",
                            "median_value": "115",
                            "earliest_observed_at": now.isoformat(),
                            "maximum_value": "130",
                            "latest_observed_at": now.isoformat(),
                            "contributing_content_count": 4,
                            "observation_count": 8,
                        }
                    ]
                },
                created_at=now,
            )
        )
        session.add(
            CreatorFeaturePerformancePattern(
                id=pattern_id,
                creator_id=creator_id,
                version=1,
                schema_version="1",
                analysis_version=CREATOR_FEATURE_PERFORMANCE_ANALYSIS_VERSION,
                evidence=feature_performance_evidence((pattern, second_pattern)),
                lineage={"content_feature_baselines": [], "latest_metric_snapshots": []},
                created_at=now,
            )
        )
        await session.commit()

    try:
        proposal = await CreateCreatorStrategyProposal(
            SqlAlchemyCreatorStrategyProposalUnitOfWork()
        ).execute(creator_id, input_data(baseline_id))
        assert proposal.evidence is not None
        signals = proposal.evidence.strategic_signals
        assert len(signals) == 2
        promoted = signals[0]
        assert promoted.feature_performance is not None
        assert promoted.feature_performance.source_pattern_artifact_id == pattern_id
        assert promoted.feature_performance.source_group_a_content_item_ids == group_a_ids
        assert promoted.feature_performance.source_group_b_content_item_ids == group_b_ids
        request = build_generation_request(proposal)
        relationships = [
            item
            for item in request.evidence
            if item.role is StrategyDraftEvidenceRole.CONTENT_PERFORMANCE_RELATIONSHIP
        ]
        assert len(relationships) == 2
        assert len({item.ref for item in relationships}) == 2
        assert all(
            item.ref.startswith("signal:feature_performance_association:")
            for item in relationships
        )
        assert {
            cast(dict[str, dict[str, str]], item.fact)["feature_performance"]["feature_name"]
            for item in relationships
        } == {"duration_ms", "cuts_per_minute"}
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(CreatorStrategyProposal).where(
                    CreatorStrategyProposal.creator_id == creator_id
                )
            )
            await session.execute(
                delete(CreatorFeaturePerformancePattern).where(
                    CreatorFeaturePerformancePattern.creator_id == creator_id
                )
            )
            await session.execute(
                delete(CreatorProfileBaseline).where(
                    CreatorProfileBaseline.creator_id == creator_id
                )
            )
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


def input_data(
    baseline_id: UUID, source_outcome_learning_id: UUID | None = None
) -> CreateCreatorStrategyProposalInput:
    return CreateCreatorStrategyProposalInput(
        source_creator_profile_baseline_id=baseline_id,
        source_outcome_learning_id=source_outcome_learning_id,
        hypothesis="Specific hooks improve retention.",
        recommended_action="Lead with the creator outcome.",
    )


def proposal(
    proposal_id: UUID, creator_id: UUID, baseline_id: UUID, created_at: datetime, hypothesis: str
) -> CreatorStrategyProposal:
    return CreatorStrategyProposal(
        id=proposal_id,
        creator_id=creator_id,
        source_creator_profile_baseline_id=baseline_id,
        hypothesis=hypothesis,
        recommended_action="Act",
        created_at=created_at,
    )


def source_profile_evidence() -> dict[str, object]:
    return {
        "schema_version": "6",
        "metrics": [
            {
                "metric_name": "views",
                "first_value": "10.0",
                "first_observed_at": "2026-09-08T00:00:00+00:00",
                "latest_value": "12.5",
                "latest_observed_at": "2026-09-09T00:00:00+00:00",
                "absolute_change": "2.5",
                "contributing_content_count": 2,
                "observation_count": 3,
            }
        ],
        "content_feature_evidence": {
            "content_items_covered": 1,
            "caption_present_content_count": 1,
            "caption_characters_total": 12,
            "hashtag_total": 2,
            "mention_total": 1,
            "duration_present_content_count": 1,
            "published_at_present_content_count": 1,
            "sources": [
                {
                    "content_item_id": "11111111-1111-1111-1111-111111111111",
                    "baseline_id": "22222222-2222-2222-2222-222222222222",
                    "version": 1,
                    "schema_version": "2",
                }
            ],
        },
        "content_understanding_evidence": {
            "creator_owned_content_item_count": 1,
            "content_items_with_feature_baseline_count": 1,
            "content_items_with_schema_v2_feature_evidence_count": 1,
            "content_items_considered_count": 1,
            "transcript_evidence_content_count": 1,
            "transcript_evidence_content_ratio": "1",
            "visual_evidence_content_count": 0,
            "visual_evidence_content_ratio": "0",
            "median_transcript_count": "1",
            "median_transcript_character_count_total": "20",
            "median_transcript_non_whitespace_character_count_total": "18",
            "median_transcript_line_count_total": "2",
            "median_transcript_whitespace_delimited_token_count_total": "4",
            "median_visual_observation_count": "0",
            "median_visual_contributing_media_asset_count": "0",
            "median_visual_observation_kind_count": "0",
        },
        "outcome_learning_evidence": {"total_count": 0, "latest": []},
        "transcript_evidence": {"unsafe": "excluded"},
        "visual_observation_evidence": {"unsafe": "excluded"},
        "provider_payload": {"unsafe": "excluded"},
    }


def expected_proposal_evidence(baseline_id: UUID, created_at: datetime) -> dict[str, object]:
    return _serialized_evidence(
        StrategyProposalEvidence.model_validate(
            {
                "schema_version": "2",
                "source_creator_profile_baseline": {
                    "id": str(baseline_id),
                    "version": 1,
                    "schema_version": "6",
                    "created_at": created_at.isoformat().replace("+00:00", "Z"),
                },
                "content_feature_evidence": source_profile_evidence()["content_feature_evidence"],
                "content_understanding_evidence": source_profile_evidence()[
                    "content_understanding_evidence"
                ],
                "outcome_learning_evidence": source_profile_evidence()[
                    "outcome_learning_evidence"
                ],
                "strategic_signals": [
                    signal_payload(
                        "feature_baseline_coverage",
                        "evidence_coverage",
                        "strong",
                        "1",
                        1,
                        baseline_id,
                    ),
                    signal_payload(
                        "transcript_evidence_coverage",
                        "evidence_coverage",
                        "strong",
                        "1",
                        1,
                        baseline_id,
                    ),
                    signal_payload(
                        "visual_evidence_coverage",
                        "evidence_coverage",
                        "sparse",
                        "0",
                        1,
                        baseline_id,
                    ),
                    signal_payload(
                        "median_transcript_token_count",
                        "content_structure",
                        None,
                        "4",
                        1,
                        baseline_id,
                    ),
                    signal_payload(
                        "median_transcript_line_count",
                        "content_structure",
                        None,
                        "2",
                        1,
                        baseline_id,
                    ),
                    signal_payload(
                        "median_visual_observation_count",
                        "content_structure",
                        None,
                        "0",
                        1,
                        baseline_id,
                    ),
                    signal_payload(
                        "median_visual_observation_kind_count",
                        "content_structure",
                        None,
                        "0",
                        1,
                        baseline_id,
                    ),
                    signal_payload(
                        "outcome_learning_availability",
                        "evidence_availability",
                        "no_evidence",
                        "0",
                        0,
                        baseline_id,
                    ),
                ],
            }
        )
    )


def _serialized_evidence(evidence: StrategyProposalEvidence) -> dict[str, object]:
    payload = evidence.model_dump(mode="json")
    signals = cast(list[dict[str, object]], payload["strategic_signals"])
    for signal in signals:
        signal.pop("feature_performance")
    return payload


def signal_payload(
    code: str,
    category: str,
    band: str | None,
    value: str,
    reference_count: int,
    baseline_id: UUID,
) -> dict[str, object]:
    return {
        "code": code,
        "category": category,
        "band": band,
        "value": value,
        "reference_count": reference_count,
        "source_profile_id": str(baseline_id),
        "source_profile_version": 1,
    }
