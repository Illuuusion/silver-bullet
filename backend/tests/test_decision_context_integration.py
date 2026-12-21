"""Stage 12A read-only selection against an isolated migrated PostgreSQL database."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic import command
from pydantic import ValidationError
from sqlalchemy import null, select, text, update
from sqlalchemy.exc import DBAPIError

from app.analytics.content_performance_associations import SemanticFeature
from app.content.models import (
    ComparablePerformanceEvidence,
    ContentItem,
    ContentKind,
    ContentMediaAsset,
    ContentPerformanceAssociation,
    ContentRepresentation,
    ContentSemanticAnnotation,
)
from app.creators.models import Creator
from app.decision.build_context import BuildDecisionContext
from app.decision.context import (
    CreatorConstraints,
    CreatorGoal,
    DecisionContextV1,
    EvidenceKind,
    EvidenceRef,
    PerformanceEvidence,
    RecentContent,
    RoutingStatus,
    SourceIdentity,
)
from app.infrastructure.persistence.content_performance_associations import (
    BuildContentPerformanceAssociation,
)
from app.infrastructure.persistence.decision_context import SqlAlchemyDecisionContextReadRepository
from app.infrastructure.persistence.decision_time_evaluation import (
    select_historical_semantic_pairs,
)
from app.social.models import SocialAccount, SocialPlatform
from test_content_datasets_integration import seed_representations
from test_content_performance_associations_integration import PRODUCER, definition, seed
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import (
    isolated_migration_db as isolated_migration_db,
)

DECISION_AT = datetime(2030, 1, 1, tzinfo=UTC)


def _reasons(context: DecisionContextV1) -> set[str]:
    return {entry.reason.value for entry in context.exclusions}


async def _decision_during_freeze(db: MigrationDatabase, table: str) -> datetime:
    """A separate transaction observes the freeze trigger after UPDATE begins."""
    async with db.sessions() as session:
        for _ in range(300):
            seen = await session.scalar(text("SELECT is_called FROM stage12a_race_signal"))
            if seen:
                result = await session.scalar(text("SELECT clock_timestamp()"))
                assert isinstance(result, datetime)
                return result
            await asyncio.sleep(0.01)
    raise AssertionError(f"freeze for {table} did not reach the race barrier")


async def _install_freeze_barrier(db: MigrationDatabase, table: str) -> None:
    assert table in {"comparable_performance_evidence", "content_performance_associations"}
    async with db.sessions() as session, session.begin():
        await session.execute(text("CREATE SEQUENCE stage12a_race_signal"))
        await session.execute(
            text("""
            CREATE FUNCTION stage12a_pause_on_freeze() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NOT OLD.is_frozen AND NEW.is_frozen THEN
                    IF nextval('stage12a_race_signal') = 1 THEN
                        PERFORM pg_sleep(1);
                    END IF;
                END IF;
                RETURN NEW;
            END $$
        """)
        )
        await session.execute(
            text(
                f"CREATE TRIGGER a_stage12a_pause BEFORE UPDATE ON {table} "
                "FOR EACH ROW EXECUTE FUNCTION stage12a_pause_on_freeze()"
            )
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_sparse_context_and_scope(isolated_migration_db: MigrationDatabase) -> None:
    db = isolated_migration_db
    creator_id, account_id, item_id = uuid4(), uuid4(), uuid4()
    other_creator, other_account = uuid4(), uuid4()
    async with db.sessions() as session, session.begin():
        session.add_all(
            [
                Creator(id=creator_id, display_name="sparse"),
                Creator(id=other_creator, display_name="other"),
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
                    fetched_at=DECISION_AT - timedelta(days=1),
                ),
                SocialAccount(
                    id=other_account,
                    creator_id=other_creator,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=str(other_account),
                    raw_payload={},
                    fetched_at=DECISION_AT - timedelta(days=1),
                ),
            ]
        )
        await session.flush()
        session.add(
            ContentItem(
                id=item_id,
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(item_id),
                kind=ContentKind.SHORT_VIDEO,
                published_at=DECISION_AT - timedelta(days=2),
                raw_payload={},
                fetched_at=DECISION_AT - timedelta(days=1),
            )
        )
    builder = BuildDecisionContext(SqlAlchemyDecisionContextReadRepository(db.sessions))
    first = await builder.execute(
        creator_id=creator_id, social_account_id=account_id, decision_at=DECISION_AT
    )
    second = await builder.execute(
        creator_id=creator_id, social_account_id=account_id, decision_at=DECISION_AT
    )
    assert first.canonical_json() == second.canonical_json()
    assert first.context_fingerprint == second.context_fingerprint
    assert first.routing_status == RoutingStatus.GENERIC_ONLY
    assert len(first.recent_content) == 1
    assert first.recent_content[0].semantic_ref is None
    assert first.recent_content[0].missing == (
        "representation_unavailable",
        "semantic_annotation_unavailable",
    )
    assert not first.performance_evidence and not first.association_evidence
    print(f"sparse context bytes={len(first.canonical_json())} selected=(1,0,0)")
    attributed = await builder.execute(
        creator_id=creator_id,
        social_account_id=account_id,
        decision_at=DECISION_AT,
        goal=CreatorGoal(text="Try a clearer opening", target_metric="views", target_horizon="24h"),
        constraints=CreatorConstraints(effort="one hour"),
    )
    assert (
        attributed.creator_goal is not None
        and attributed.creator_goal.attribution == "creator_request"
    )
    assert (
        attributed.creator_constraints is not None
        and attributed.creator_constraints.attribution == "creator_request"
    )
    assert attributed.context_fingerprint != first.context_fingerprint
    with pytest.raises(ValueError, match="creator scope"):
        await builder.execute(
            creator_id=other_creator, social_account_id=account_id, decision_at=DECISION_AT
        )
    with pytest.raises(ValueError, match="not selected"):
        await builder.execute(
            creator_id=creator_id,
            social_account_id=account_id,
            decision_at=DECISION_AT,
            required_evidence_refs=(EvidenceRef(kind=EvidenceKind.CONTENT, id=uuid4()),),
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_positive_context_and_current_semantic_availability(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id, account_id, ids = await seed(db, end=15)
    association = await BuildContentPerformanceAssociation(db.sessions).execute(
        definition(creator_id, account_id, SemanticFeature.HOOK_PRESENT)
    )
    assert isinstance(association, ContentPerformanceAssociation) and association.is_frozen
    builder = BuildDecisionContext(SqlAlchemyDecisionContextReadRepository(db.sessions))
    context = await builder.execute(
        creator_id=creator_id,
        social_account_id=account_id,
        decision_at=DECISION_AT,
        semantic_producer=PRODUCER,
    )
    assert len(context.recent_content) == 10
    assert context.coverage_evidence.content.omitted_count == 5
    assert context.evidence_quality.semantic_count > 0
    assert context.evidence_quality.semantic_validation_status.value == "unmeasured"
    assert context.performance_evidence
    assert any(row.ref.id == association.id for row in context.association_evidence)
    assert association.available_at is not None and association.available_at <= DECISION_AT
    assert all(row.available_at <= DECISION_AT for row in context.performance_evidence)
    assert all(
        isinstance(row.target_content_source, SourceIdentity)
        for row in context.performance_evidence
    )
    assert all(
        isinstance(row.representation_source, SourceIdentity)
        for row in context.performance_evidence
    )
    assert context.routing_status == RoutingStatus.WEAK_EVIDENCE_EXPERIMENT
    assert context.allowed_success_measures
    with pytest.raises(ValidationError):
        PerformanceEvidence.model_validate(
            {
                **context.performance_evidence[0].model_dump(mode="json"),
                "comparison_policy_version": 2,
            }
        )
    with pytest.raises(ValidationError):
        RecentContent.model_validate(
            {
                **context.recent_content[0].model_dump(mode="json"),
                "representation_version": 2,
            }
        )
    assert len(context.allowed_evidence_refs) == len(set(context.allowed_evidence_refs))
    assert len(context.canonical_json()) < 65536
    print(
        f"positive context bytes={len(context.canonical_json())} "
        f"selected=({len(context.recent_content)},"
        f"{len(context.performance_evidence)},{len(context.association_evidence)})"
    )
    # The same annotation postdates its content's historical publication. The
    # Stage 11.5 selector rejects it; current-decision selection accepts it.
    async with db.sessions() as session:
        historical = await select_historical_semantic_pairs(session, ids, DECISION_AT, PRODUCER)
    assert historical == {}
    assert any(row.semantic_ref is not None for row in context.recent_content)
    wrong_producer = await builder.execute(
        creator_id=creator_id,
        social_account_id=account_id,
        decision_at=DECISION_AT,
        semantic_producer=type(PRODUCER)("test", "other", "runtime-v1", "config-v1"),
    )
    assert wrong_producer.association_evidence == ()
    assert "association_producer_mismatch" in {
        row.reason.value for row in wrong_producer.exclusions
    }
    _, _, other_ids = await seed(db, creator_id=creator_id, end=15)
    again = await builder.execute(
        creator_id=creator_id,
        social_account_id=account_id,
        decision_at=DECISION_AT,
        semantic_producer=PRODUCER,
    )
    assert again.context_fingerprint == context.context_fingerprint
    with pytest.raises(ValueError, match="not selected"):
        await builder.execute(
            creator_id=creator_id,
            social_account_id=account_id,
            decision_at=DECISION_AT,
            semantic_producer=PRODUCER,
            required_evidence_refs=(EvidenceRef(kind=EvidenceKind.CONTENT, id=other_ids[0]),),
        )
    async with db.sessions() as session, session.begin():
        representation_ref = context.recent_content[0].representation_ref
        assert representation_ref is not None
        annotation = await session.scalar(
            select(ContentSemanticAnnotation).where(
                ContentSemanticAnnotation.representation_id == representation_ref.id
            )
        )
        assert annotation is not None
        session.add(
            ContentSemanticAnnotation(
                representation_id=annotation.representation_id,
                representation_fingerprint=annotation.representation_fingerprint,
                annotation_schema_version=annotation.annotation_schema_version,
                provider=annotation.provider,
                model=annotation.model,
                runtime_version=annotation.runtime_version,
                prompt_template_version=annotation.prompt_template_version,
                config_version=annotation.config_version,
                input_fingerprint=annotation.input_fingerprint,
                identity_sha256=uuid4().hex * 2,
                output_fingerprint=annotation.output_fingerprint,
                status=annotation.status,
                payload=annotation.payload,
                available_at=null(),
            )
        )
        session.add(
            ContentSemanticAnnotation(
                representation_id=annotation.representation_id,
                representation_fingerprint=annotation.representation_fingerprint,
                annotation_schema_version=2,
                provider=annotation.provider,
                model=annotation.model,
                runtime_version=annotation.runtime_version,
                prompt_template_version=annotation.prompt_template_version,
                config_version=annotation.config_version,
                input_fingerprint=annotation.input_fingerprint,
                identity_sha256=uuid4().hex * 2,
                output_fingerprint=annotation.output_fingerprint,
                status=annotation.status,
                payload=annotation.payload,
            )
        )
        session.add(
            ContentSemanticAnnotation(
                representation_id=annotation.representation_id,
                representation_fingerprint=annotation.representation_fingerprint,
                annotation_schema_version=1,
                provider=annotation.provider,
                model=annotation.model,
                runtime_version=annotation.runtime_version,
                prompt_template_version=annotation.prompt_template_version,
                config_version=annotation.config_version,
                input_fingerprint=annotation.input_fingerprint,
                identity_sha256=uuid4().hex * 2,
                output_fingerprint=annotation.output_fingerprint,
                status=annotation.status,
                payload=annotation.payload,
                available_at=DECISION_AT + timedelta(days=1),
            )
        )
        session.add(
            ContentSemanticAnnotation(
                representation_id=annotation.representation_id,
                representation_fingerprint=annotation.representation_fingerprint,
                annotation_schema_version=1,
                provider="other-producer",
                model="other-model",
                runtime_version="other-runtime",
                prompt_template_version=1,
                config_version="other-config",
                input_fingerprint=annotation.input_fingerprint,
                identity_sha256=uuid4().hex * 2,
                output_fingerprint=annotation.output_fingerprint,
                status=annotation.status,
                payload=annotation.payload,
            )
        )
    after_null = await builder.execute(
        creator_id=creator_id,
        social_account_id=account_id,
        decision_at=DECISION_AT,
        semantic_producer=PRODUCER,
    )
    assert "semantic_availability_unknown" in {row.reason.value for row in after_null.exclusions}
    assert "unsupported_semantic_version" in {row.reason.value for row in after_null.exclusions}
    assert "semantic_not_yet_available" in {row.reason.value for row in after_null.exclusions}
    auto_pinned = await builder.execute(
        creator_id=creator_id, social_account_id=account_id, decision_at=DECISION_AT
    )
    assert auto_pinned.evidence_quality.semantic_producer is not None
    assert auto_pinned.evidence_quality.semantic_producer.model == PRODUCER.model


@pytest.mark.integration
@pytest.mark.asyncio
async def test_missing_association_and_semantics_are_valid(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id, account_id, _ = await seed(db, end=15)
    builder = BuildDecisionContext(SqlAlchemyDecisionContextReadRepository(db.sessions))
    without_association = await builder.execute(
        creator_id=creator_id,
        social_account_id=account_id,
        decision_at=DECISION_AT,
        semantic_producer=PRODUCER,
    )
    assert without_association.performance_evidence
    assert not without_association.association_evidence
    assert without_association.routing_status == RoutingStatus.WEAK_EVIDENCE_EXPERIMENT
    without_semantics = await builder.execute(
        creator_id=creator_id,
        social_account_id=account_id,
        decision_at=DECISION_AT,
        semantic_producer=type(PRODUCER)("test", "unsupported-producer", "runtime-v1", "config-v1"),
    )
    assert without_semantics.performance_evidence
    assert not any(item.semantic_ref for item in without_semantics.recent_content)
    assert all(
        item.primary_topic is None and item.hook_present is None
        for item in without_semantics.recent_content
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_semantics_without_stage_10_is_valid(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    first_rep, _, _ = await seed_representations(db)
    async with db.sessions() as session, session.begin():
        rep = await session.get(ContentRepresentation, first_rep)
        assert rep is not None
        asset = await session.get(ContentMediaAsset, rep.media_asset_id)
        assert asset is not None
        item = await session.get(ContentItem, asset.content_item_id)
        assert item is not None
        account = await session.get(SocialAccount, item.social_account_id)
        assert account is not None
        await session.execute(
            update(ContentItem)
            .where(ContentItem.id == item.id)
            .values(published_at=DECISION_AT - timedelta(days=30))
        )
        session.add(
            ContentSemanticAnnotation(
                representation_id=rep.id,
                representation_fingerprint=rep.input_sha256,
                annotation_schema_version=1,
                provider=PRODUCER.provider,
                model=PRODUCER.model,
                runtime_version=PRODUCER.runtime_version,
                prompt_template_version=PRODUCER.prompt_template_version,
                config_version=PRODUCER.config_version,
                input_fingerprint=uuid4().hex * 2,
                identity_sha256=uuid4().hex * 2,
                output_fingerprint=uuid4().hex * 2,
                status="completed",
                payload={
                    "content_summary": None,
                    "primary_topic": {"text": "fixture", "evidence_refs": ["fixture"]},
                    "hook": {"present": False, "description": None, "evidence_refs": []},
                    "call_to_action": {"present": False, "description": None, "evidence_refs": []},
                },
            )
        )
        creator_id, account_id = account.creator_id, account.id
    context = await BuildDecisionContext(
        SqlAlchemyDecisionContextReadRepository(db.sessions)
    ).execute(
        creator_id=creator_id,
        social_account_id=account_id,
        decision_at=DECISION_AT,
        semantic_producer=PRODUCER,
    )
    assert any(item.semantic_ref for item in context.recent_content)
    assert not context.performance_evidence and not context.association_evidence
    assert context.routing_status == RoutingStatus.GENERIC_ONLY


@pytest.mark.integration
@pytest.mark.asyncio
async def test_bounds_and_other_creator_evidence_do_not_change_scope(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id, account_id, _ = await seed(db, end=18)
    association_builder = BuildContentPerformanceAssociation(db.sessions)
    for feature, cutoff in (
        (SemanticFeature.HOOK_PRESENT, 14),
        (SemanticFeature.CALL_TO_ACTION_PRESENT, 14),
        (SemanticFeature.PRIMARY_TOPIC, 14),
        (SemanticFeature.HOOK_PRESENT, 15),
    ):
        result = await association_builder.execute(
            definition(
                creator_id,
                account_id,
                feature,
                datetime(2026, 8, 1, tzinfo=UTC) + timedelta(days=cutoff),
            )
        )
        assert isinstance(result, ContentPerformanceAssociation)
    builder = BuildDecisionContext(SqlAlchemyDecisionContextReadRepository(db.sessions))
    context = await builder.execute(
        creator_id=creator_id,
        social_account_id=account_id,
        decision_at=DECISION_AT,
        semantic_producer=PRODUCER,
    )
    assert len(context.recent_content) == 10
    assert len(context.performance_evidence) == 10
    assert len(context.association_evidence) == 3
    assert context.coverage_evidence.content.omitted_count == 8
    assert context.coverage_evidence.performance.omitted_count == 3
    assert context.coverage_evidence.associations.omitted_count == 1
    assert [item.published_at for item in context.recent_content] == sorted(
        (item.published_at for item in context.recent_content), reverse=True
    )
    other_creator, _, other_ids = await seed(db, end=15)
    again = await builder.execute(
        creator_id=creator_id,
        social_account_id=account_id,
        decision_at=DECISION_AT,
        semantic_producer=PRODUCER,
    )
    assert again.context_fingerprint == context.context_fingerprint
    with pytest.raises(ValueError, match="not selected"):
        await builder.execute(
            creator_id=creator_id,
            social_account_id=account_id,
            decision_at=DECISION_AT,
            semantic_producer=PRODUCER,
            required_evidence_refs=(EvidenceRef(kind=EvidenceKind.CONTENT, id=other_ids[0]),),
        )
    with pytest.raises(ValueError, match="creator scope"):
        await builder.execute(
            creator_id=other_creator, social_account_id=account_id, decision_at=DECISION_AT
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_stage10_freeze_uses_wall_clock_after_transaction_start(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    await _install_freeze_barrier(db, "comparable_performance_evidence")
    task = asyncio.create_task(seed(db, end=15))
    decision_at = await _decision_during_freeze(db, "comparable_performance_evidence")
    creator_id, account_id, _ = await task
    async with db.sessions() as session:
        artifact = await session.scalar(select(ComparablePerformanceEvidence).limit(1))
        assert artifact is not None
        assert artifact.available_at is not None
        assert artifact.created_at <= decision_at < artifact.available_at
    context = await BuildDecisionContext(
        SqlAlchemyDecisionContextReadRepository(db.sessions)
    ).execute(creator_id=creator_id, social_account_id=account_id, decision_at=decision_at)
    assert context.performance_evidence == ()
    assert "performance_artifact_after_decision" in _reasons(context)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_stage11_freeze_uses_wall_clock_after_transaction_start(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id, account_id, _ = await seed(db, end=15)
    await _install_freeze_barrier(db, "content_performance_associations")
    task = asyncio.create_task(
        BuildContentPerformanceAssociation(db.sessions).execute(
            definition(creator_id, account_id, SemanticFeature.HOOK_PRESENT)
        )
    )
    decision_at = await _decision_during_freeze(db, "content_performance_associations")
    artifact = await task
    assert isinstance(artifact, ContentPerformanceAssociation)
    assert artifact.available_at is not None
    assert artifact.created_at <= decision_at < artifact.available_at
    context = await BuildDecisionContext(
        SqlAlchemyDecisionContextReadRepository(db.sessions)
    ).execute(
        creator_id=creator_id,
        social_account_id=account_id,
        decision_at=decision_at,
        semantic_producer=PRODUCER,
    )
    assert context.performance_evidence
    assert context.association_evidence == ()
    assert "association_artifact_after_decision" in _reasons(context)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_future_baseline_source_excludes_stage10_and_stage11_transitively(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id, account_id, _ = await seed(
        db, end=15, future_baseline_metric_at=DECISION_AT + timedelta(days=1)
    )
    artifact = await BuildContentPerformanceAssociation(db.sessions).execute(
        definition(creator_id, account_id, SemanticFeature.HOOK_PRESENT)
    )
    assert isinstance(artifact, ContentPerformanceAssociation)
    assert artifact.available_at is not None and artifact.available_at <= DECISION_AT
    context = await BuildDecisionContext(
        SqlAlchemyDecisionContextReadRepository(db.sessions)
    ).execute(
        creator_id=creator_id,
        social_account_id=account_id,
        decision_at=DECISION_AT,
        semantic_producer=PRODUCER,
    )
    assert context.performance_evidence == ()
    assert context.association_evidence == ()
    assert "performance_source_after_decision" in _reasons(context)
    assert "association_source_after_decision" in _reasons(context)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_legacy_unknown_availability_is_not_inferred_from_created_at(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id, account_id, _ = await seed(db, end=15)
    artifact = await BuildContentPerformanceAssociation(db.sessions).execute(
        definition(creator_id, account_id, SemanticFeature.HOOK_PRESENT)
    )
    assert isinstance(artifact, ContentPerformanceAssociation)
    # Trusted fixture path simulates pre-0035 rows. Production trigger remains immutable.
    async with db.sessions() as session, session.begin():
        await session.execute(
            text(
                "ALTER TABLE comparable_performance_evidence "
                "DISABLE TRIGGER comparable_performance_immutable"
            )
        )
        await session.execute(
            text("UPDATE comparable_performance_evidence SET available_at = NULL")
        )
        await session.execute(
            text(
                "ALTER TABLE comparable_performance_evidence "
                "ENABLE TRIGGER comparable_performance_immutable"
            )
        )
        await session.execute(
            text(
                "ALTER TABLE content_performance_associations "
                "DISABLE TRIGGER content_performance_association_immutable"
            )
        )
        await session.execute(
            text("UPDATE content_performance_associations SET available_at = NULL")
        )
        await session.execute(
            text(
                "ALTER TABLE content_performance_associations "
                "ENABLE TRIGGER content_performance_association_immutable"
            )
        )
    # A populated 0034 -> 0035 migration keeps unknown legacy availability NULL.
    await db.engine.dispose()
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0034_decision_time_evaluation")
        command.upgrade(alembic_config(), "0035_finalized_evidence_availability")
        command.upgrade(alembic_config(), "head")
    context = await BuildDecisionContext(
        SqlAlchemyDecisionContextReadRepository(db.sessions)
    ).execute(
        creator_id=creator_id,
        social_account_id=account_id,
        decision_at=DECISION_AT,
        semantic_producer=PRODUCER,
    )
    assert context.performance_evidence == () and context.association_evidence == ()
    assert "performance_artifact_availability_unknown" in _reasons(context)
    assert "association_artifact_availability_unknown" in _reasons(context)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_finalized_artifact_availability_is_immutable(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id, account_id, _ = await seed(db, end=15)
    artifact = await BuildContentPerformanceAssociation(db.sessions).execute(
        definition(creator_id, account_id, SemanticFeature.HOOK_PRESENT)
    )
    assert isinstance(artifact, ContentPerformanceAssociation)
    async with db.sessions() as session:
        stage10 = await session.scalar(select(ComparablePerformanceEvidence).limit(1))
        assert stage10 is not None
    for table, identity in (
        ("comparable_performance_evidence", stage10.id),
        ("content_performance_associations", artifact.id),
    ):
        with pytest.raises(DBAPIError, match="immutable"):
            async with db.sessions() as session, session.begin():
                await session.execute(
                    text(f"UPDATE {table} SET available_at = clock_timestamp() WHERE id = :id"),
                    {"id": identity},
                )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_0035_schema_and_empty_downgrade_round_trip(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    async with db.sessions() as session:
        rows = (
            await session.execute(
                text("""
            SELECT table_name, data_type, is_nullable, column_default
            FROM information_schema.columns
            WHERE table_name IN (
                'comparable_performance_evidence', 'content_performance_associations'
            ) AND column_name = 'available_at'
            ORDER BY table_name
        """)
            )
        ).all()
        assert len(rows) == 2
        assert all(
            row.data_type == "timestamp with time zone"
            and row.is_nullable == "YES"
            and row.column_default is None
            for row in rows
        )
    await db.engine.dispose()
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0034_decision_time_evaluation")
        command.upgrade(alembic_config(), "0035_finalized_evidence_availability")
    async with db.sessions() as session:
        assert await session.scalar(text("SELECT version_num FROM alembic_version")) == (
            "0035_finalized_evidence_availability"
        )
