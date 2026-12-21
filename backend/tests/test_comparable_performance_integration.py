"""Stage 10 PostgreSQL provenance, scope, lifecycle and concurrency proofs."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

from app.analytics.comparable_measurements import ComparableRawMetric, DerivedComparableMetric
from app.analytics.comparable_performance import UnavailablePerformanceEvidence
from app.analytics.metric_horizons import MetricHorizon
from app.content.models import ComparablePerformanceEvidence, ComparablePerformanceEvidenceMember
from app.creators.models import Creator
from app.infrastructure.persistence.comparable_performance import (
    BuildComparablePerformanceEvidence,
    ComparablePerformanceEvidenceReads,
)
from app.infrastructure.persistence.social_content import SqlAlchemyIngestionUnitOfWork
from app.social.application.dtos import (
    NormalizedContentIngestion,
    NormalizedContentItem,
    NormalizedMetricSnapshot,
    NormalizedSocialAccount,
    ProviderPayloadInput,
)
from app.social.application.service import PersistNormalizedContent
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import (
    isolated_migration_db as isolated_migration_db,
)

PUBLISHED = datetime(2026, 9, 1, tzinfo=UTC)


async def ingest(
    db: MigrationDatabase,
    creator_id: UUID,
    account: str,
    content: str,
    published: datetime | None,
    observations: tuple[tuple[str, int, timedelta], ...],
) -> tuple[UUID, tuple[UUID, ...]]:
    fetched = PUBLISHED + timedelta(days=60)

    def payload(kind: str, suffix: str, value: dict[str, object]) -> ProviderPayloadInput:
        return ProviderPayloadInput(
            provider="instagram",
            resource_type=kind,
            external_id=suffix,
            payload=value,
            provider_api_version="v1",
            fetched_at=fetched,
        )

    metric_rows = tuple(
        NormalizedMetricSnapshot(
            metric_name=name,
            metric_value=Decimal(value),
            observed_at=(published or PUBLISHED) + age,
            fetched_at=fetched,
            provider_payload=payload(
                "metrics", content, {"name": name, "value": value, "age": str(age)}
            ),
        )
        for name, value, age in observations
    )
    record = NormalizedContentIngestion(
        social_account=NormalizedSocialAccount(
            creator_id=creator_id,
            provider="instagram",
            provider_account_id=account,
            handle=account,
            display_name=account,
            raw_payload={},
            provider_api_version="v1",
            fetched_at=fetched,
        ),
        account_payload=payload("account", account, {"account": account}),
        content_item=NormalizedContentItem(
            provider_content_id=content,
            kind="short_video",
            caption=None,
            permalink=None,
            published_at=published,
            duration_seconds=None,
            raw_payload={},
            provider_api_version="v1",
            fetched_at=fetched,
        ),
        content_payload=payload("content", content, {"content": content}),
        metric_snapshots=metric_rows,
    )
    result = await PersistNormalizedContent(SqlAlchemyIngestionUnitOfWork(db.sessions)).execute(
        record
    )
    return result.content_item.id, tuple(row.id for row in result.metric_snapshots)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_exact_population_is_frozen_and_concurrent_build_is_idempotent(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id, other_creator = uuid4(), uuid4()
    async with db.sessions() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Stage 10"),
                Creator(id=other_creator, display_name="other"),
            ]
        )
        await session.commit()
    historical: list[tuple[UUID, UUID]] = []
    for number, views in enumerate((10, 20, 30, 40, 50), 1):
        content_id, snapshot_ids = await ingest(
            db,
            creator_id,
            "main",
            f"historical-{number}",
            PUBLISHED - timedelta(days=number),
            (("views", views, timedelta(hours=24)),),
        )
        historical.append((content_id, snapshot_ids[0]))
    target_id, target_snapshots = await ingest(
        db,
        creator_id,
        "main",
        "target",
        PUBLISHED,
        (
            ("views", 1, timedelta(hours=2)),
            ("views", 35, timedelta(hours=24)),
            ("views", 100, timedelta(days=30)),
            ("likes", 7, timedelta(hours=24)),
            ("reach", 20, timedelta(hours=24)),
        ),
    )
    # These otherwise valid observations must not enter the baseline.
    await ingest(
        db,
        creator_id,
        "main",
        "future",
        PUBLISHED + timedelta(days=1),
        (("views", 999, timedelta(hours=24)),),
    )
    await ingest(
        db,
        creator_id,
        "other-account",
        "other-account-content",
        PUBLISHED - timedelta(days=7),
        (("views", 999, timedelta(hours=24)),),
    )
    await ingest(
        db,
        other_creator,
        "other-creator",
        "other-creator-content",
        PUBLISHED - timedelta(days=8),
        (("views", 999, timedelta(hours=24)),),
    )
    await ingest(
        db,
        creator_id,
        "main",
        "late",
        PUBLISHED - timedelta(days=9),
        (("views", 999, timedelta(hours=27)),),
    )
    await ingest(
        db,
        creator_id,
        "main",
        "missing-metric",
        PUBLISHED - timedelta(days=10),
        (("likes", 999, timedelta(hours=24)),),
    )

    builder = BuildComparablePerformanceEvidence(db.sessions)
    first, concurrent = await asyncio.gather(
        builder.execute(
            creator_id=creator_id,
            content_item_id=target_id,
            horizon=MetricHorizon.HOURS_24,
            metric=ComparableRawMetric.VIEWS,
        ),
        builder.execute(
            creator_id=creator_id,
            content_item_id=target_id,
            horizon=MetricHorizon.HOURS_24,
            metric=ComparableRawMetric.VIEWS,
        ),
    )
    assert isinstance(first, ComparablePerformanceEvidence)
    assert isinstance(concurrent, ComparablePerformanceEvidence)
    assert first.id == concurrent.id
    assert first.available_at is not None and first.available_at == concurrent.available_at
    assert first.target_snapshot_id == target_snapshots[1]
    assert first.target_value == Decimal(35)
    assert first.median_value == Decimal(30)
    assert first.percentile_rank == Decimal("0.600000000000")
    assert first.ratio_to_median == Decimal("1.166666666667")
    assert first.member_count == 5 and first.is_frozen
    assert (
        first.schema_version
        == first.horizon_policy_version
        == first.comparison_policy_version
        == first.metric_formula_version
        == 1
    )
    reads = ComparablePerformanceEvidenceReads(db.sessions)
    recovered = await reads.by_id(first.id)
    members = await reads.members(first.id)
    assert recovered is not None and recovered.fingerprint == first.fingerprint
    assert (await reads.by_fingerprint(first.fingerprint)).id == first.id  # type: ignore[union-attr]
    assert (
        len(await reads.for_target(target_id, MetricHorizon.HOURS_24, ComparableRawMetric.VIEWS))
        == 1
    )
    assert {member.content_item_id for member in members} == {item_id for item_id, _ in historical}
    assert {member.snapshot_id for member in members} == {
        snapshot_id for _, snapshot_id in historical
    }
    assert [member.ordinal for member in members] == list(range(5))
    assert [member.metric_value for member in members] == [
        Decimal(50),
        Decimal(40),
        Decimal(30),
        Decimal(20),
        Decimal(10),
    ]
    assert all(member.age_seconds == 86400 for member in members)
    assert (
        await builder.execute(
            creator_id=creator_id,
            content_item_id=target_id,
            horizon=MetricHorizon.HOURS_24,
            metric=ComparableRawMetric.VIEWS,
        )
    ).id == first.id  # type: ignore[union-attr]

    # PostgreSQL forbids parent edits and later membership insertions.
    async with db.sessions() as session:
        with pytest.raises(DBAPIError):
            await session.execute(
                update(ComparablePerformanceEvidence)
                .where(ComparablePerformanceEvidence.id == first.id)
                .values(target_value=Decimal(90))
            )
        await session.rollback()
    async with db.sessions() as session:
        with pytest.raises(DBAPIError):
            session.add(
                ComparablePerformanceEvidenceMember(
                    evidence_id=first.id,
                    ordinal=5,
                    content_item_id=target_id,
                    published_at=PUBLISHED,
                    observed_at=PUBLISHED + timedelta(hours=24),
                    age_seconds=86400,
                    snapshot_id=target_snapshots[1],
                    metric_value=Decimal(35),
                )
            )
            await session.flush()
        await session.rollback()

    new_id, _ = await ingest(
        db,
        creator_id,
        "main",
        "new-historical",
        PUBLISHED - timedelta(days=11),
        (("views", 60, timedelta(hours=24)),),
    )
    second = await builder.execute(
        creator_id=creator_id,
        content_item_id=target_id,
        horizon=MetricHorizon.HOURS_24,
        metric=ComparableRawMetric.VIEWS,
    )
    assert isinstance(second, ComparablePerformanceEvidence)
    assert second.id != first.id and second.population_fingerprint != first.population_fingerprint
    assert second.member_count == 6 and new_id in {
        member.content_item_id for member in await reads.members(second.id)
    }
    assert len(await reads.members(first.id)) == 5
    async with db.sessions() as session:
        count = await session.scalar(
            select(func.count()).select_from(ComparablePerformanceEvidence)
        )
    assert count == 2
    from historical_migration_copy import historical_copy

    async with historical_copy(db, "0032_comparable_performance_evidence") as historical_db:
        with (
            migration_url(historical_db.url),
            pytest.raises(RuntimeError, match="cannot downgrade"),
        ):
            command.downgrade(alembic_config(), "0031_content_semantic_annotations")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_missing_zero_and_derived_same_event(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id = uuid4()
    async with db.sessions() as session:
        session.add(Creator(id=creator_id, display_name="Stage 10 rates"))
        await session.commit()
    for number in range(1, 6):
        await ingest(
            db,
            creator_id,
            "rates",
            f"baseline-{number}",
            PUBLISHED - timedelta(days=number),
            (("likes", 0, timedelta(hours=24)), ("reach", 10, timedelta(hours=24))),
        )
    target_id, snapshots = await ingest(
        db,
        creator_id,
        "rates",
        "target",
        PUBLISHED,
        (("likes", 0, timedelta(hours=24)), ("reach", 10, timedelta(hours=24))),
    )
    builder = BuildComparablePerformanceEvidence(db.sessions)
    result = await builder.execute(
        creator_id=creator_id,
        content_item_id=target_id,
        horizon=MetricHorizon.HOURS_24,
        metric=DerivedComparableMetric.LIKE_RATE,
    )
    assert isinstance(result, ComparablePerformanceEvidence)
    assert result.target_value == 0 and result.median_value == 0 and result.ratio_to_median is None
    assert (
        result.target_snapshot_id == snapshots[0]
        and result.target_denominator_snapshot_id == snapshots[1]
    )
    assert all(
        member.denominator_snapshot_id is not None
        for member in await ComparablePerformanceEvidenceReads(db.sessions).members(result.id)
    )
    absent = await builder.execute(
        creator_id=creator_id,
        content_item_id=target_id,
        horizon=MetricHorizon.HOURS_24,
        metric=ComparableRawMetric.VIEWS,
    )
    assert (
        isinstance(absent, UnavailablePerformanceEvidence)
        and absent.status == "missing_target_observation"
    )
    unavailable = await builder.execute(
        creator_id=creator_id,
        content_item_id=target_id,
        horizon=MetricHorizon.HOURS_72,
        metric=DerivedComparableMetric.LIKE_RATE,
    )
    assert (
        isinstance(unavailable, UnavailablePerformanceEvidence)
        and unavailable.status == "missing_target_observation"
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_schema_inventory_and_empty_downgrade_roundtrip(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    async with db.sessions() as session:
        tables = (
            (
                await session.execute(
                    text(
                        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                        "AND tablename LIKE 'comparable_performance_%'"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert set(tables) == {
        "comparable_performance_evidence",
        "comparable_performance_evidence_members",
    }
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0031_content_semantic_annotations")
        command.upgrade(alembic_config(), "head")
    async with db.sessions() as session:
        restored = (
            (
                await session.execute(
                    text(
                        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                        "AND tablename LIKE 'comparable_performance_%'"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert set(restored) == set(tables)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_population_minimum_missing_publication_and_outside_tolerance(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id = uuid4()
    async with db.sessions() as session:
        session.add(Creator(id=creator_id, display_name="Stage 10 unavailable"))
        await session.commit()
    target_id, _ = await ingest(
        db,
        creator_id,
        "minimum",
        "target",
        PUBLISHED,
        (("views", 0, timedelta(hours=24)),),
    )
    for number in range(1, 5):
        await ingest(
            db,
            creator_id,
            "minimum",
            f"valid-{number}",
            PUBLISHED - timedelta(days=number),
            (("views", number * 10, timedelta(hours=24)),),
        )
    builder = BuildComparablePerformanceEvidence(db.sessions)
    insufficient = await builder.execute(
        creator_id=creator_id,
        content_item_id=target_id,
        horizon=MetricHorizon.HOURS_24,
        metric=ComparableRawMetric.VIEWS,
    )
    assert isinstance(insufficient, UnavailablePerformanceEvidence)
    assert (
        insufficient.status == "insufficient_population"
        and insufficient.eligible_population_count == 4
    )
    late_id, _ = await ingest(
        db,
        creator_id,
        "minimum",
        "late-target",
        PUBLISHED - timedelta(days=10),
        (("views", 100, timedelta(hours=27)),),
    )
    late = await builder.execute(
        creator_id=creator_id,
        content_item_id=late_id,
        horizon=MetricHorizon.HOURS_24,
        metric=ComparableRawMetric.VIEWS,
    )
    assert isinstance(late, UnavailablePerformanceEvidence)
    assert late.status == "missing_target_observation"
    unknown_id, _ = await ingest(
        db,
        creator_id,
        "minimum",
        "unknown-published",
        None,
        (("views", 100, timedelta(hours=24)),),
    )
    unknown = await builder.execute(
        creator_id=creator_id,
        content_item_id=unknown_id,
        horizon=MetricHorizon.HOURS_24,
        metric=ComparableRawMetric.VIEWS,
    )
    assert isinstance(unknown, UnavailablePerformanceEvidence)
    assert unknown.status == "not_comparable"
    await ingest(
        db,
        creator_id,
        "minimum",
        "valid-5",
        PUBLISHED - timedelta(days=5),
        (("views", 50, timedelta(hours=24)),),
    )
    observed = await builder.execute(
        creator_id=creator_id,
        content_item_id=target_id,
        horizon=MetricHorizon.HOURS_24,
        metric=ComparableRawMetric.VIEWS,
    )
    assert isinstance(observed, ComparablePerformanceEvidence)
    assert observed.target_value == 0 and observed.member_count == 5
