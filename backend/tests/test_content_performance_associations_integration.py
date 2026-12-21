"""Stage 11 PostgreSQL exact join, concurrency, and frozen lifecycle proof."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from typing import cast
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

from app.analytics.content_performance_associations import (
    AssociationAnalysisDefinitionV1,
    SemanticFeature,
    UnavailableAssociation,
)
from app.content.models import (
    ComparablePerformanceEvidence,
    ComparablePerformanceEvidenceMember,
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
    ContentPerformanceAssociation,
    ContentPerformanceAssociationMember,
    ContentRepresentation,
    ContentSemanticAnnotation,
    ContentVideoAnalysis,
    MetricSnapshot,
)
from app.content.representation import input_sha256
from app.content.semantic_annotations import SemanticProducer
from app.creators.models import Creator
from app.infrastructure.persistence.content_performance_associations import (
    BuildContentPerformanceAssociation,
    ContentPerformanceAssociationReads,
)
from app.social.models import ProviderPayload, ProviderResourceType, SocialAccount, SocialPlatform
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import (
    isolated_migration_db as isolated_migration_db,
)

PUBLISHED = datetime(2026, 8, 1, tzinfo=UTC)
PRODUCER = SemanticProducer("test", "model@sha256:abc", "runtime-v1", "config-v1")


async def seed(
    db: MigrationDatabase,
    creator_id: UUID | None = None,
    account_id: UUID | None = None,
    start: int = 0,
    end: int = 18,
    future_baseline_metric_at: datetime | None = None,
) -> tuple[UUID, UUID, list[UUID]]:
    new_creator = creator_id is None
    new_account = account_id is None
    creator_id, account_id = creator_id or uuid4(), account_id or uuid4()
    content_ids: list[UUID] = []
    snapshots: list[UUID] = []
    async with db.sessions() as session, session.begin():
        if new_creator:
            session.add(Creator(id=creator_id, display_name="association fixture"))
        if new_account:
            session.add(
                SocialAccount(
                    id=account_id,
                    creator_id=creator_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=str(account_id),
                    raw_payload={},
                    fetched_at=PUBLISHED,
                )
            )
        await session.flush()
        if start:
            historical = (
                await session.execute(
                    select(ContentItem.id, MetricSnapshot.id)
                    .join(MetricSnapshot, MetricSnapshot.content_item_id == ContentItem.id)
                    .where(ContentItem.social_account_id == account_id)
                    .order_by(ContentItem.published_at, ContentItem.id)
                    .limit(5)
                )
            ).all()
            content_ids.extend(row[0] for row in historical)
            snapshots.extend(row[1] for row in historical)
        for number in range(start, end):
            published = PUBLISHED + timedelta(days=number)
            item = ContentItem(
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(uuid4()),
                kind=ContentKind.SHORT_VIDEO,
                published_at=published,
                raw_payload={},
                fetched_at=PUBLISHED,
            )
            session.add(item)
            await session.flush()
            content_ids.append(item.id)
            payload = ProviderPayload(
                platform=SocialPlatform.INSTAGRAM,
                resource_type=ProviderResourceType.METRICS,
                external_id=str(item.id),
                content_item_id=item.id,
                payload_sha256=f"{number + 1:064x}",
                payload={},
                fetched_at=PUBLISHED,
            )
            session.add(payload)
            await session.flush()
            snapshot = MetricSnapshot(
                content_item_id=item.id,
                provider_payload_id=payload.id,
                metric_name="views",
                metric_value=Decimal(100),
                observed_at=published + timedelta(hours=24),
                fetched_at=PUBLISHED,
                **(
                    {"metric_available_at": future_baseline_metric_at}
                    if number == 0 and future_baseline_metric_at
                    else {}
                ),
            )
            session.add(snapshot)
            await session.flush()
            snapshots.append(snapshot.id)
            source_sha = f"{number + 100:064x}"
            asset = ContentMediaAsset(
                content_item_id=item.id,
                acquisition_state=ContentMediaAcquisitionState.STORED,
                storage_key=f"association-{number}",
                media_kind=ContentMediaKind.VIDEO,
                content_type="video/mp4",
                byte_size=1,
                sha256=source_sha,
            )
            session.add(asset)
            await session.flush()
            video = ContentVideoAnalysis(
                media_asset_id=asset.id,
                source_sha256=source_sha,
                schema_version=1,
                measurement_version=3,
                config_version="scene-0.30",
                status="observed",
                duration_seconds=Decimal("4"),
                width=800,
                height=240,
                frame_rate="25/1",
                has_video_stream=True,
                has_audio_stream=False,
                cut_count=0,
            )
            session.add(video)
            await session.flush()
            representation = ContentRepresentation(
                media_asset_id=asset.id,
                source_sha256=source_sha,
                schema_version=1,
                representation_version=1,
                input_sha256=input_sha256(asset.id, source_sha, video.id, None, None, None),
                video_analysis_id=video.id,
                duration_seconds=Decimal("4"),
                evidence={"duration_seconds": "4", "timeline": []},
            )
            session.add(representation)
            await session.flush()
            if number < 5:
                continue
            hook = number >= 10
            annotation = ContentSemanticAnnotation(
                representation_id=representation.id,
                representation_fingerprint=source_sha,
                annotation_schema_version=1,
                provider=PRODUCER.provider,
                model=PRODUCER.model,
                runtime_version=PRODUCER.runtime_version,
                prompt_template_version=1,
                config_version=PRODUCER.config_version,
                input_fingerprint=source_sha,
                identity_sha256=sha256(f"{account_id}:{number}:annotation".encode()).hexdigest(),
                output_fingerprint=source_sha,
                status="insufficient_evidence" if number == 16 else "completed",
                payload={
                    "content_summary": None,
                    "primary_topic": {
                        "text": "alpha" if number < 10 else "zeta",
                        "evidence_refs": ["fixture"],
                    },
                    "hook": {
                        "present": hook,
                        "description": "opening" if hook else None,
                        "evidence_refs": ["fixture"] if hook else [],
                    },
                    "call_to_action": {
                        "present": hook,
                        "description": "follow" if hook else None,
                        "evidence_refs": ["fixture"] if hook else [],
                    },
                },
            )
            session.add(annotation)
            await session.flush()
            evidence = ComparablePerformanceEvidence(
                id=uuid4(),
                fingerprint=sha256(f"{account_id}:{number}:evidence".encode()).hexdigest(),
                population_fingerprint=sha256(
                    f"{account_id}:{number}:population".encode()
                ).hexdigest(),
                target_content_item_id=item.id,
                creator_id=creator_id,
                social_account_id=account_id,
                provider="instagram",
                content_kind="short_video",
                representation_id=representation.id,
                metric_name="views",
                metric_unit="count",
                horizon="24h",
                schema_version=1,
                horizon_policy_version=1,
                comparison_policy_version=1,
                metric_formula_version=1,
                target_published_at=published,
                target_observed_at=published + timedelta(hours=24),
                target_age_seconds=Decimal(86400),
                target_snapshot_id=snapshot.id,
                target_value=Decimal(100),
                member_count=5,
                median_value=Decimal(100),
                percentile_rank=Decimal("0.5"),
                difference_from_median=Decimal(0),
                ratio_to_median=(
                    None if number == 17 else Decimal("0.8") + Decimal(number - 5) / 10
                ),
            )
            session.add(evidence)
            await session.flush()
            # Stage 10's frozen parent requires five exact historical members.
            for ordinal in range(5):
                session.add(
                    ComparablePerformanceEvidenceMember(
                        evidence_id=evidence.id,
                        ordinal=ordinal,
                        content_item_id=content_ids[ordinal],
                        published_at=PUBLISHED + timedelta(days=ordinal),
                        observed_at=PUBLISHED + timedelta(days=ordinal, hours=24),
                        age_seconds=Decimal(86400),
                        snapshot_id=snapshots[ordinal],
                        metric_value=Decimal(100),
                    )
                )
            await session.flush()
            await session.execute(
                update(ComparablePerformanceEvidence)
                .where(ComparablePerformanceEvidence.id == evidence.id)
                .values(is_frozen=True)
            )
    return creator_id, account_id, content_ids


def definition(
    creator_id: UUID,
    account_id: UUID,
    feature: SemanticFeature,
    cutoff: datetime = PUBLISHED + timedelta(days=14),
) -> AssociationAnalysisDefinitionV1:
    return AssociationAnalysisDefinitionV1(
        creator_id=creator_id,
        social_account_id=account_id,
        provider="instagram",
        content_kind="short_video",
        semantic_producer=PRODUCER,
        feature=feature,
        metric_name="views",
        metric_unit="count",
        horizon="24h",
        analysis_cutoff_published_at=cutoff,
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_exact_members_cutoff_concurrency_and_immutability(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id, account_id, content_ids = await seed(db, end=15)
    builder = BuildContentPerformanceAssociation(db.sessions)
    request = definition(creator_id, account_id, SemanticFeature.HOOK_PRESENT)
    first, concurrent = await asyncio.gather(builder.execute(request), builder.execute(request))
    assert isinstance(first, ContentPerformanceAssociation)
    assert isinstance(concurrent, ContentPerformanceAssociation)
    assert first.id == concurrent.id and first.is_frozen
    assert first.available_at is not None and first.available_at == concurrent.available_at
    assert first.candidate_count == first.eligible_count == first.member_count == 10
    assert first.summary == {
        "groups": [
            {"value": "false", "count": 5, "median": "1.000000000000"},
            {"value": "true", "count": 5, "median": "1.500000000000"},
        ],
        "median_difference": "0.500000000000",
        "median_ratio": "1.500000000000",
    }
    reads = ContentPerformanceAssociationReads(db.sessions)
    members = await reads.members(first.id)
    assert len(members) == 10
    assert [member.content_item_id for member in members] == content_ids[5:15]
    assert all(
        member.representation_id and member.annotation_id and member.performance_evidence_id
        for member in members
    )
    original_members = [
        (
            member.representation_id,
            member.annotation_id,
            member.performance_evidence_id,
            member.content_item_id,
            member.feature_value,
            member.performance_value,
            member.ordinal,
        )
        for member in members
    ]
    async with db.sessions() as session:
        for member in members:
            annotation = await session.get(ContentSemanticAnnotation, member.annotation_id)
            evidence = await session.get(
                ComparablePerformanceEvidence, member.performance_evidence_id
            )
            assert annotation is not None and evidence is not None
            assert annotation.representation_id == member.representation_id
            assert evidence.representation_id == member.representation_id
            assert evidence.target_content_item_id == member.content_item_id
            assert evidence.ratio_to_median == member.performance_value
    assert isinstance(await builder.execute(request), ContentPerformanceAssociation)
    for incompatible in (
        replace(request, semantic_producer=replace(PRODUCER, model="other@sha256:def")),
        replace(request, semantic_producer=replace(PRODUCER, prompt_template_version=2)),
        replace(request, semantic_producer=replace(PRODUCER, config_version="config-v2")),
        replace(request, metric_name="likes"),
        replace(request, horizon="72h"),
    ):
        unavailable = await builder.execute(incompatible)
        assert isinstance(unavailable, UnavailableAssociation)
        assert unavailable.eligible_count == 0
    with pytest.raises(ValueError, match="scope"):
        await builder.execute(replace(request, provider="tiktok"))
    await seed(db, creator_id, account_id, start=15, end=18)
    fixed_cutoff = await builder.execute(request)
    assert isinstance(fixed_cutoff, ContentPerformanceAssociation)
    assert fixed_cutoff.id == first.id
    assert fixed_cutoff.cohort_fingerprint == first.cohort_fingerprint
    assert fixed_cutoff.summary == first.summary
    assert [
        (
            member.representation_id,
            member.annotation_id,
            member.performance_evidence_id,
            member.content_item_id,
            member.feature_value,
            member.performance_value,
            member.ordinal,
        )
        for member in await reads.members(first.id)
    ] == original_members
    _, other_account_id, _ = await seed(db, creator_id)
    assert (await builder.execute(request)).id == first.id  # type: ignore[union-attr]
    other_account = await builder.execute(replace(request, social_account_id=other_account_id))
    assert isinstance(other_account, ContentPerformanceAssociation)
    assert other_account.id != first.id
    later = await builder.execute(
        definition(
            creator_id,
            account_id,
            SemanticFeature.HOOK_PRESENT,
            PUBLISHED + timedelta(days=17),
        )
    )
    assert isinstance(later, ContentPerformanceAssociation)
    assert later.id != first.id
    assert (
        later.candidate_count,
        later.eligible_count,
        later.excluded_missing_feature,
        later.excluded_missing_performance,
    ) == (13, 11, 1, 1)
    assert (await reads.by_id(first.id)).member_count == 10  # type: ignore[union-attr]
    async with db.sessions() as session, session.begin():
        await session.execute(
            text(
                "CREATE FUNCTION reject_association_test_member() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'forced member failure'; END $$"
            )
        )
        await session.execute(
            text(
                "CREATE TRIGGER reject_association_test_member BEFORE INSERT "
                "ON content_performance_association_members FOR EACH ROW "
                "EXECUTE FUNCTION reject_association_test_member()"
            )
        )
    try:
        with pytest.raises(DBAPIError, match="forced member failure"):
            await builder.execute(
                definition(creator_id, account_id, SemanticFeature.CALL_TO_ACTION_PRESENT)
            )
        async with db.sessions() as session:
            assert (
                await session.scalar(
                    select(func.count()).select_from(ContentPerformanceAssociation)
                )
                == 3
            )
    finally:
        async with db.sessions() as session, session.begin():
            await session.execute(
                text(
                    "DROP TRIGGER reject_association_test_member "
                    "ON content_performance_association_members"
                )
            )
            await session.execute(text("DROP FUNCTION reject_association_test_member()"))
    cta = await builder.execute(
        definition(creator_id, account_id, SemanticFeature.CALL_TO_ACTION_PRESENT)
    )
    topic = await builder.execute(definition(creator_id, account_id, SemanticFeature.PRIMARY_TOPIC))
    assert isinstance(cta, ContentPerformanceAssociation)
    assert isinstance(topic, ContentPerformanceAssociation)
    groups = cast(list[dict[str, object]], topic.summary["groups"])
    assert [group["value"] for group in groups] == ["alpha", "zeta"]
    assert isinstance(
        await builder.execute(
            definition(
                creator_id,
                account_id,
                SemanticFeature.HOOK_PRESENT,
                PUBLISHED + timedelta(days=3),
            )
        ),
        UnavailableAssociation,
    )
    assert (await reads.by_id(first.id)).id == first.id  # type: ignore[union-attr]
    async with db.sessions() as session:
        assert (
            await session.scalar(select(func.count()).select_from(ContentPerformanceAssociation))
            == 5
        )
    for statement in (
        text(
            "INSERT INTO content_performance_associations SELECT * "
            "FROM content_performance_associations WHERE id = :id"
        ).bindparams(id=first.id),
        update(ContentPerformanceAssociation)
        .where(ContentPerformanceAssociation.id == first.id)
        .values(is_frozen=False),
        update(ContentPerformanceAssociation)
        .where(ContentPerformanceAssociation.id == first.id)
        .values(candidate_count=11),
        text("DELETE FROM content_performance_associations WHERE id = :id").bindparams(id=first.id),
        update(ContentPerformanceAssociationMember)
        .where(ContentPerformanceAssociationMember.association_id == first.id)
        .values(feature_value="changed"),
        text(
            "DELETE FROM content_performance_association_members WHERE association_id = :id"
        ).bindparams(id=first.id),
        text(
            "INSERT INTO content_performance_association_members "
            "(association_id, ordinal, representation_id, annotation_id, "
            "performance_evidence_id, content_item_id, published_at, feature_value, "
            "performance_value) SELECT association_id, 10, representation_id, annotation_id, "
            "performance_evidence_id, content_item_id, published_at, feature_value, "
            "performance_value FROM content_performance_association_members "
            "WHERE association_id = :id AND ordinal = 0"
        ).bindparams(id=first.id),
    ):
        with pytest.raises(DBAPIError, match="immutable"):
            async with db.sessions() as session, session.begin():
                await session.execute(statement)
    from historical_migration_copy import historical_copy

    async with historical_copy(db, "0033_content_performance_associations") as historical:
        with migration_url(historical.url), pytest.raises(RuntimeError, match="cannot downgrade"):
            command.downgrade(alembic_config(), "0032_comparable_performance_evidence")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_empty_migration_roundtrip(isolated_migration_db: MigrationDatabase) -> None:
    db = isolated_migration_db
    async with db.sessions() as session:
        before = set(
            (
                await session.scalars(
                    text(
                        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                        "AND tablename LIKE 'content_performance_association%'"
                    )
                )
            ).all()
        )
    assert before == {"content_performance_associations", "content_performance_association_members"}
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0032_comparable_performance_evidence")
        command.upgrade(alembic_config(), "head")
    async with db.sessions() as session:
        after = set(
            (
                await session.scalars(
                    text(
                        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                        "AND tablename LIKE 'content_performance_association%'"
                    )
                )
            ).all()
        )
    assert after == before
