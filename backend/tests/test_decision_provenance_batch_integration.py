"""PostgreSQL query growth and equivalence for Stage 12A provenance."""

from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

import pytest
from sqlalchemy import event, select
from sqlalchemy.engine import Connection, ExecutionContext
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.content_performance_associations import SemanticFeature
from app.content.models import (
    ComparablePerformanceEvidence,
    ComparablePerformanceEvidenceMember,
    ContentPerformanceAssociation,
    MetricSnapshot,
)
from app.decision.context import DecisionContextV1, ExclusionReason
from app.infrastructure.persistence.content_performance_associations import (
    BuildContentPerformanceAssociation,
)
from app.infrastructure.persistence.content_representations import (
    select_current_representation,
    select_current_representations,
)
from app.infrastructure.persistence.decision_context import (
    SqlAlchemyDecisionContextReadRepository,
    performance_availability_reason,
)
from test_content_performance_associations_integration import PUBLISHED, definition, seed
from test_decision_context_integration import DECISION_AT
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
PerformanceRow = ComparablePerformanceEvidence


async def measured_context(
    db: MigrationDatabase, creator: UUID, account: UUID, *, future_boundary: bool = False
) -> tuple[DecisionContextV1, list[tuple[str, Any]]]:
    statements: list[tuple[str, Any]] = []

    def record(
        conn: Connection,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        statements.append((statement, parameters))

    event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        context = await SqlAlchemyDecisionContextReadRepository(db.sessions).read_context(
            creator_id=creator, social_account_id=account, decision_at=DECISION_AT
        )
        if future_boundary:
            from app.infrastructure.persistence.decision_refresh import currentness_identity

            async with db.sessions() as session:
                await currentness_identity(session, account, DECISION_AT + timedelta(days=1))
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    return context, statements


async def test_association_query_growth_and_limit(isolated_migration_db: MigrationDatabase):
    db = isolated_migration_db
    creator, account, _ = await seed(db, end=15)
    builder = BuildContentPerformanceAssociation(db.sessions)
    counts: list[int] = []
    future_counts: list[int] = []
    built: list[ContentPerformanceAssociation] = []
    statements: list[tuple[str, Any]] = []
    for number in range(30):
        row = await builder.execute(
            definition(
                creator,
                account,
                SemanticFeature.HOOK_PRESENT,
                PUBLISHED + timedelta(days=20, hours=number),
            )
        )
        assert isinstance(row, ContentPerformanceAssociation)
        built.append(row)
        if number + 1 in (1, 3, 10, 30):
            context, statements = await measured_context(db, creator, account)
            counts.append(len(statements))
            expected = sorted(
                built,
                key=lambda r: (
                    -r.analysis_cutoff_published_at.timestamp(),
                    r.feature,
                    r.metric_name,
                    r.horizon,
                    -cast(datetime, r.available_at).timestamp(),
                    str(r.id),
                ),
            )[:3]
            assert [r.ref.id for r in context.association_evidence] == [r.id for r in expected]
            print(f"association candidates={number + 1} queries={len(statements)}")
            future_context, future_statements = await measured_context(
                db, creator, account, future_boundary=True
            )
            assert future_context.canonical_json() == context.canonical_json()
            future_counts.append(len(future_statements))
            print(f"future association candidates={number + 1} queries={len(future_statements)}")
    assert max(counts) == min(counts)
    assert max(counts) <= 20
    assert max(future_counts) == min(future_counts)
    assert max(future_counts) <= 78
    # Explain the actual emitted query set, with exact driver bind parameters.
    async with db.engine.connect() as connection:
        for statement, parameters in statements:
            if (
                "content_performance_association_members" in statement
                or "comparable_performance_evidence" in statement
                or "LEFT JOIN LATERAL" in statement
            ):
                result = await connection.exec_driver_sql(
                    "EXPLAIN (ANALYZE, BUFFERS) " + statement, parameters
                )
                print("\n".join(result.scalars()))


async def test_performance_query_growth_and_reference_provenance(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
):
    db = isolated_migration_db
    counts: list[int] = []
    for size in (1, 3, 10, 30):
        creator, account, ids = await seed(db, end=size + 5)
        context, statements = await measured_context(db, creator, account)
        counts.append(len(statements))
        assert len(context.performance_evidence) == min(size, 10)
        print(f"performance candidates={size} queries={len(statements)}")

        async def legacy_currentness(session: AsyncSession, identities: list[UUID]):
            return {
                identity: await select_current_representation(session, identity)
                for identity in identities
            }

        with monkeypatch.context() as guard:
            guard.setattr(
                "app.infrastructure.persistence.decision_context.select_current_representations",
                legacy_currentness,
            )
            reference, _ = await measured_context(db, creator, account)
        assert context.canonical_json() == reference.canonical_json()
        async with db.sessions() as session:
            batch = await select_current_representations(session, ids)
            for identity in ids:
                old = await select_current_representation(session, identity)
                new = batch[identity]
                assert tuple(row.id if row else None for row in old) == tuple(
                    row.id if row else None for row in new
                )
            for cutoff in (DECISION_AT, PUBLISHED):
                rows = (
                    await session.execute(
                        select(
                            ComparablePerformanceEvidence, performance_availability_reason(cutoff)
                        ).where(ComparablePerformanceEvidence.social_account_id == account)
                    )
                ).all()
                for row, reason in rows:
                    old_reason = await _performance_availability(session, row, cutoff, {})
                    assert old_reason == (ExclusionReason(reason) if reason else None)
    assert max(counts) == min(counts)
    assert max(counts) <= 16


async def _performance_availability(
    session: AsyncSession,
    evidence: PerformanceRow,
    decision_at: datetime,
    cache: dict[UUID, ExclusionReason | None],
) -> ExclusionReason | None:
    """Validate frozen artifact and every exact target/baseline metric source."""
    if evidence.id in cache:
        return cache[evidence.id]
    reason: ExclusionReason | None = None
    if not evidence.is_frozen or evidence.available_at is None:
        reason = ExclusionReason.PERFORMANCE_ARTIFACT_AVAILABILITY_UNKNOWN
    elif evidence.available_at > decision_at:
        reason = ExclusionReason.PERFORMANCE_ARTIFACT_AFTER_DECISION
    else:
        members = tuple(
            (
                await session.scalars(
                    select(ComparablePerformanceEvidenceMember).where(
                        ComparablePerformanceEvidenceMember.evidence_id == evidence.id
                    )
                )
            ).all()
        )
        source_ids = [evidence.target_snapshot_id] + [member.snapshot_id for member in members]
        if evidence.target_denominator_snapshot_id is not None:
            source_ids.append(evidence.target_denominator_snapshot_id)
        source_ids.extend(
            member.denominator_snapshot_id
            for member in members
            if member.denominator_snapshot_id is not None
        )
        sources = tuple(
            (
                await session.scalars(
                    select(MetricSnapshot).where(MetricSnapshot.id.in_(source_ids))
                )
            ).all()
        )
        if len(members) != evidence.member_count or len(sources) != len(set(source_ids)):
            reason = ExclusionReason.PERFORMANCE_PROVENANCE_INCOMPLETE
        elif any(source.metric_available_at is None for source in sources):
            reason = ExclusionReason.PERFORMANCE_SOURCE_AVAILABILITY_UNKNOWN
        elif any(
            max(cast("datetime", source.metric_available_at), source.fetched_at) > decision_at
            or source.observed_at > decision_at
            for source in sources
        ):
            reason = ExclusionReason.PERFORMANCE_SOURCE_AFTER_DECISION
    cache[evidence.id] = reason
    return reason


async def legacy_association_ids(db: MigrationDatabase, creator: UUID, account: UUID) -> list[UUID]:
    """Original exhaustive provenance reads before canonical selection, fixture definitions only."""
    from app.content.models import (
        ContentPerformanceAssociationMember,
        ContentRepresentation,
        ContentSemanticAnnotation,
    )
    from app.decision.context import SemanticProducerIdentity
    from app.infrastructure.persistence.decision_context import (
        _producer,  # pyright: ignore[reportPrivateUsage]
    )
    from test_content_performance_associations_integration import PRODUCER

    selected: list[ContentPerformanceAssociation] = []
    pinned = SemanticProducerIdentity.model_validate(PRODUCER.canonical())
    async with db.sessions() as session:
        rows = (
            await session.scalars(
                select(ContentPerformanceAssociation).where(
                    ContentPerformanceAssociation.creator_id == creator,
                    ContentPerformanceAssociation.social_account_id == account,
                )
            )
        ).all()
        for row in rows:
            members = (
                await session.scalars(
                    select(ContentPerformanceAssociationMember).where(
                        ContentPerformanceAssociationMember.association_id == row.id
                    )
                )
            ).all()
            anns = (
                await session.scalars(
                    select(ContentSemanticAnnotation).where(
                        ContentSemanticAnnotation.id.in_([m.annotation_id for m in members])
                    )
                )
            ).all()
            reps = (
                await session.scalars(
                    select(ContentRepresentation).where(
                        ContentRepresentation.id.in_([m.representation_id for m in members])
                    )
                )
            ).all()
            source_ids = {m.performance_evidence_id for m in members}
            sources = (
                await session.scalars(
                    select(PerformanceRow).where(PerformanceRow.id.in_(source_ids))
                )
            ).all()
            if (
                len(members) != row.member_count
                or len(anns) != row.member_count
                or len(reps) != row.member_count
                or len(sources) != len(source_ids)
            ):
                continue
            if any(
                ann.available_at is None
                or ann.available_at > DECISION_AT
                or _producer(ann) != pinned
                for ann in anns
            ):
                continue
            if any(rep.available_at is None or rep.available_at > DECISION_AT for rep in reps):
                continue
            current = [
                await select_current_representation(session, m.content_item_id) for m in members
            ]
            if any(
                rep is None or rep.id != member.representation_id
                for (_, rep), member in zip(current, members, strict=True)
            ):
                continue
            reasons = [
                await _performance_availability(session, source, DECISION_AT, {})
                for source in sources
            ]
            if any(reason is not None for reason in reasons):
                continue
            selected.append(row)
    return [
        row.id
        for row in sorted(
            selected,
            key=lambda r: (
                -r.analysis_cutoff_published_at.timestamp(),
                r.feature,
                r.metric_name,
                r.horizon,
                -cast(datetime, r.available_at).timestamp(),
                str(r.id),
            ),
        )[:3]
    ]


@pytest.mark.parametrize("invalid_sources", [False, True])
async def test_original_association_selector_equivalence(
    isolated_migration_db: MigrationDatabase,
    invalid_sources: bool,
):
    from sqlalchemy import text, update

    db = isolated_migration_db
    creator, account, _ = await seed(
        db,
        end=18,
        future_baseline_metric_at=DECISION_AT + timedelta(days=1) if invalid_sources else None,
    )
    builder = BuildContentPerformanceAssociation(db.sessions)
    rows: list[ContentPerformanceAssociation] = []
    for feature in SemanticFeature:
        for hour in (0, 1):
            row = await builder.execute(
                definition(
                    creator,
                    account,
                    feature,
                    PUBLISHED + timedelta(days=20, hours=hour),
                )
            )
            assert isinstance(row, ContentPerformanceAssociation)
            rows.append(row)
    async with db.sessions.begin() as session:
        await session.execute(
            text(
                "ALTER TABLE content_performance_associations "
                "DISABLE TRIGGER content_performance_association_immutable"
            )
        )
        # Equal cutoffs/availability exercise UUID and feature tie-breaks. An invalid
        # high-ranking row must be excluded before the three-row limit is applied.
        await session.execute(
            update(ContentPerformanceAssociation)
            .where(ContentPerformanceAssociation.social_account_id == account)
            .values(available_at=DECISION_AT - timedelta(days=1))
        )
        await session.execute(
            update(ContentPerformanceAssociation)
            .where(ContentPerformanceAssociation.id == rows[-1].id)
            .values(
                member_count=999,
                eligible_count=999,
                candidate_count=999,
                excluded_missing_feature=0,
                excluded_missing_performance=0,
            )
        )
        await session.execute(
            text(
                "ALTER TABLE content_performance_associations "
                "ENABLE TRIGGER content_performance_association_immutable"
            )
        )
    expected = await legacy_association_ids(db, creator, account)
    context, _ = await measured_context(db, creator, account)
    assert [entry.ref.id for entry in context.association_evidence] == expected
    assert len(expected) == (0 if invalid_sources else 3)
