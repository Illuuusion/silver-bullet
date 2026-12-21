"""PostgreSQL source immutability and availability migration checks."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import null, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.metric_horizons import MetricHorizon
from app.content.models import (
    AsOfPerformanceBaselineMember,
    ContentAudioAnalysis,
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
    ContentRepresentation,
    ContentSemanticAnnotation,
    ContentTranscript,
    ContentTranscriptSegment,
    ContentVideoAnalysis,
    ContentVideoCut,
    ContentVisualOcrAnalysis,
    ContentVisualOcrFrame,
    MetricSnapshot,
)
from app.content.semantic_annotations import SemanticProducer
from app.content.semantic_evaluation import HumanLabel
from app.creators.models import Creator
from app.infrastructure.persistence.content_representations import BuildContentRepresentation
from app.infrastructure.persistence.decision_time_evaluation import (
    BuildPerformanceExampleManifest,
    PerformanceEvaluationReads,
    build_coverage_report,
    select_historical_semantic_pairs,
)
from app.infrastructure.persistence.semantic_evaluation import (
    RecordSemanticHumanLabel,
    SemanticEvaluationReads,
)
from app.social.models import ProviderPayload, ProviderResourceType, SocialAccount, SocialPlatform
from test_comparable_performance_integration import ingest
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import (
    isolated_migration_db as isolated_migration_db,
)


async def _semantic_pair(
    session: AsyncSession,
    content_id: UUID,
    *,
    availability: datetime | None = None,
    representation_legacy: bool = False,
    annotation_legacy: bool = False,
    annotated: bool = True,
    stored: bool = True,
    provider: str = "fixture",
) -> tuple[ContentRepresentation, ContentSemanticAnnotation | None]:
    # Test-only exact source fixture; None uses the database write-clock default.
    sha = uuid4().hex * 2
    asset = ContentMediaAsset(
        content_item_id=content_id,
        acquisition_state=(
            ContentMediaAcquisitionState.STORED
            if stored
            else ContentMediaAcquisitionState.REFERENCED
        ),
        storage_key=sha if stored else None,
        source_url=None if stored else f"https://example.test/{sha}",
        media_kind=ContentMediaKind.VIDEO,
        content_type="video/mp4" if stored else None,
        byte_size=1 if stored else None,
        sha256=sha,
    )
    session.add(asset)
    await session.flush()
    video = ContentVideoAnalysis(
        media_asset_id=asset.id,
        source_sha256=sha,
        schema_version=1,
        measurement_version=3,
        config_version="fixture",
        status="observed",
        duration_seconds=Decimal(4),
        width=100,
        height=100,
        frame_rate="25/1",
        has_video_stream=True,
        has_audio_stream=False,
        cut_count=0,
    )
    session.add(video)
    await session.flush()
    rep_availability = (
        {"available_at": null()}
        if representation_legacy
        else {}
        if availability is None
        else {"available_at": availability}
    )
    representation = ContentRepresentation(
        media_asset_id=asset.id,
        source_sha256=sha,
        schema_version=1,
        representation_version=1,
        input_sha256=uuid4().hex * 2,
        video_analysis_id=video.id,
        duration_seconds=Decimal(4),
        evidence={"timeline": []},
        **rep_availability,
    )
    session.add(representation)
    await session.flush()
    annotation = None
    if annotated:
        ann_availability = (
            {"available_at": null()}
            if annotation_legacy
            else {}
            if availability is None
            else {"available_at": availability}
        )
        annotation = ContentSemanticAnnotation(
            representation_id=representation.id,
            representation_fingerprint=uuid4().hex * 2,
            annotation_schema_version=1,
            provider=provider,
            model="fixture",
            runtime_version="1",
            prompt_template_version=1,
            config_version="1",
            input_fingerprint=uuid4().hex * 2,
            identity_sha256=uuid4().hex * 2,
            output_fingerprint=uuid4().hex * 2,
            status="completed",
            payload={},
            **ann_availability,
        )
        session.add(annotation)
        await session.flush()
    return representation, annotation


@pytest.mark.integration
@pytest.mark.asyncio
async def test_manifest_and_coverage_select_the_same_historical_semantic_pair(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id, account_id = uuid4(), uuid4()
    published = datetime.now(UTC) + timedelta(days=1)
    cutoff = published + timedelta(days=1)
    producer = SemanticProducer("fixture", "fixture", "1", "1")
    names = (
        "later_pair",
        "nonstored",
        "two_pairs",
        "other_producer",
        "boundary",
        "legacy_rep",
        "legacy_ann",
    )
    async with db.sessions() as session, session.begin():
        session.add(Creator(id=creator_id, display_name="semantic pair fixture"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=published,
            )
        )
        await session.flush()
        content_ids: dict[str, UUID] = {}
        for name in names:
            item = ContentItem(
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=f"semantic-{name}",
                kind=ContentKind.SHORT_VIDEO,
                published_at=published,
                raw_payload={},
                fetched_at=published,
            )
            session.add(item)
            await session.flush()
            content_ids[name] = item.id
        await _semantic_pair(
            session,
            content_ids["later_pair"],
            availability=published - timedelta(hours=3),
            annotated=False,
        )
        later_rep, later_ann = await _semantic_pair(
            session, content_ids["later_pair"], availability=published - timedelta(hours=2)
        )
        await _semantic_pair(
            session,
            content_ids["nonstored"],
            availability=published - timedelta(hours=2),
            stored=False,
        )
        await _semantic_pair(
            session,
            content_ids["nonstored"],
            availability=published - timedelta(hours=1),
            annotated=False,
        )
        first_rep, first_ann = await _semantic_pair(
            session, content_ids["two_pairs"], availability=published - timedelta(hours=3)
        )
        await _semantic_pair(
            session, content_ids["two_pairs"], availability=published - timedelta(hours=2)
        )
        await _semantic_pair(
            session,
            content_ids["other_producer"],
            availability=published - timedelta(hours=1),
            provider="other",
        )
        boundary_rep, boundary_ann = await _semantic_pair(
            session, content_ids["boundary"], availability=published
        )
        await _semantic_pair(
            session,
            content_ids["legacy_rep"],
            availability=published,
            representation_legacy=True,
        )
        await _semantic_pair(
            session,
            content_ids["legacy_ann"],
            availability=published,
            annotation_legacy=True,
        )
    manifest = await BuildPerformanceExampleManifest(db.sessions).execute(
        creator_id=creator_id,
        social_account_id=account_id,
        evaluation_cutoff=cutoff,
        semantic_producer=producer,
    )
    coverage = await build_coverage_report(
        creator_id=creator_id,
        social_account_id=account_id,
        evaluation_cutoff=cutoff,
        semantic_producer=producer,
        session_factory=db.sessions,
    )
    row = next(
        value
        for value in coverage
        if value.metric_name == "views" and value.horizon == MetricHorizon.HOURS_24
    )
    assert row.total_posts == 7 and row.semantic_feature_available == 3
    examples = await PerformanceEvaluationReads(db.sessions).examples(creator_id, manifest.id)
    by_content = {example.content_item_id: example for example in examples}
    assert len(by_content) == row.total_posts
    assert (
        sum(example.annotation_id is not None for example in examples)
        == row.semantic_feature_available
    )
    async with db.sessions() as session:
        selected_pairs = await select_historical_semantic_pairs(
            session, list(content_ids.values()), cutoff, producer
        )
    assert row.semantic_feature_available == len(selected_pairs)
    for content_id, example in by_content.items():
        pair = selected_pairs.get(content_id)
        assert (example.annotation_id is not None) == (pair is not None)
        if pair is not None:
            assert (example.representation_id, example.annotation_id) == (
                pair[0].id,
                pair[1].id,
            )
    assert later_ann is not None and first_ann is not None and boundary_ann is not None
    assert (
        by_content[content_ids["later_pair"]].representation_id,
        by_content[content_ids["later_pair"]].annotation_id,
    ) == (later_rep.id, later_ann.id)
    assert (
        by_content[content_ids["two_pairs"]].representation_id,
        by_content[content_ids["two_pairs"]].annotation_id,
    ) == (first_rep.id, first_ann.id)
    assert (
        by_content[content_ids["boundary"]].representation_id,
        by_content[content_ids["boundary"]].annotation_id,
    ) == (boundary_rep.id, boundary_ann.id)
    for name in ("nonstored", "other_producer", "legacy_rep", "legacy_ann"):
        assert by_content[content_ids[name]].annotation_id is None
    # Fresh session proves exact persisted provenance, including write availability.
    async with db.sessions() as session:
        persisted = await session.get(ContentRepresentation, later_rep.id)
        annotation = await session.get(ContentSemanticAnnotation, later_ann.id)
        boundary = await session.get(ContentRepresentation, boundary_rep.id)
        assert persisted is not None and annotation is not None and boundary is not None
        assert persisted.available_at == published - timedelta(hours=2)
        assert annotation.available_at == published - timedelta(hours=2)
        assert boundary.available_at == published
        assert annotation.provider == producer.provider and annotation.model == producer.model
        assert by_content[content_ids["later_pair"]].feature_available_at == published - timedelta(
            hours=2
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_transaction_start_does_not_make_late_semantics_historically_available(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id, account_id = uuid4(), uuid4()
    async with db.sessions() as session, session.begin():
        session.add(Creator(id=creator_id, display_name="transaction clock fixture"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
        )
        await session.flush()
        item = ContentItem(
            social_account_id=account_id,
            platform=SocialPlatform.INSTAGRAM,
            external_content_id="transaction-clock",
            kind=ContentKind.SHORT_VIDEO,
            published_at=datetime.now(UTC),
            raw_payload={},
            fetched_at=datetime.now(UTC),
        )
        session.add(item)
        await session.flush()
        content_id = item.id
    async with db.sessions() as session, session.begin():
        transaction_start = await session.scalar(text("SELECT transaction_timestamp()"))
        decision_time = await session.scalar(text("SELECT clock_timestamp()"))
        assert transaction_start is not None and decision_time is not None
        await session.execute(
            text("UPDATE content_items SET published_at = :decision WHERE id = :id"),
            {"decision": decision_time, "id": content_id},
        )
        await session.execute(text("SELECT pg_sleep(0.03)"))
        representation, annotation = await _semantic_pair(session, content_id)
        assert annotation is not None
    cutoff = datetime.now(UTC) + timedelta(days=2)
    async with db.sessions() as session:
        rep = await session.get(ContentRepresentation, representation.id)
        ann = await session.get(ContentSemanticAnnotation, annotation.id)
        assert rep is not None and ann is not None
        assert rep.created_at <= decision_time < rep.available_at
        assert ann.created_at <= decision_time < ann.available_at
    producer = SemanticProducer("fixture", "fixture", "1", "1")
    manifest = await BuildPerformanceExampleManifest(db.sessions).execute(
        creator_id=creator_id,
        social_account_id=account_id,
        evaluation_cutoff=cutoff,
        semantic_producer=producer,
    )
    examples = await PerformanceEvaluationReads(db.sessions).examples(creator_id, manifest.id)
    assert len(examples) == 1 and examples[0].annotation_id is None
    coverage = await build_coverage_report(
        creator_id=creator_id,
        social_account_id=account_id,
        evaluation_cutoff=cutoff,
        semantic_producer=producer,
        session_factory=db.sessions,
    )
    assert all(row.semantic_feature_available == 0 for row in coverage)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_canonical_sources_reject_direct_mutation_and_allow_insert(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id = uuid4()
    async with db.sessions() as session:
        session.add(Creator(id=creator_id, display_name="Stage 11.5"))
        await session.commit()
    content_id, snapshot_ids = await ingest(
        db,
        creator_id,
        "stage-115",
        "content-1",
        datetime(2026, 9, 1, tzinfo=UTC),
        (("views", 42, timedelta(hours=24)),),
    )
    snapshot_id = snapshot_ids[0]
    async with db.sessions() as session:
        snapshot = await session.get(MetricSnapshot, snapshot_id)
        assert snapshot is not None and snapshot.metric_available_at is not None
        metric_payload_id = snapshot.provider_payload_id
        content = await session.get(ContentItem, content_id)
        assert content is not None
        account_id = content.social_account_id
        asset = ContentMediaAsset(
            content_item_id=content_id,
            acquisition_state=ContentMediaAcquisitionState.STORED,
            storage_key="stage-115-test",
            media_kind=ContentMediaKind.VIDEO,
            content_type="video/mp4",
            byte_size=1,
            sha256="a" * 64,
        )
        session.add(asset)
        await session.flush()
        session.add(
            ContentVideoAnalysis(
                media_asset_id=asset.id,
                source_sha256="a" * 64,
                schema_version=1,
                measurement_version=3,
                config_version="scene-0.30",
                status="observed",
                duration_seconds=Decimal(4),
                width=800,
                height=240,
                frame_rate="25/1",
                has_video_stream=True,
                has_audio_stream=False,
                cut_count=0,
            )
        )
        await session.commit()
        asset_id = asset.id
    representation = await BuildContentRepresentation(db.sessions).execute(asset_id)
    assert representation.id is not None
    assert (await BuildContentRepresentation(db.sessions).execute(asset_id)).id == representation.id
    recorder = RecordSemanticHumanLabel(db.sessions)
    human = HumanLabel(representation.id, "hook.present", "true", "reviewer-1")
    first_label = await recorder.execute(creator_id=creator_id, label=human)
    assert (await recorder.execute(creator_id=creator_id, label=human)).id == first_label.id
    with pytest.raises(ValueError, match="outside creator scope"):
        await recorder.execute(creator_id=uuid4(), label=human)
    for statement, row_id in (
        ("UPDATE metric_snapshots SET metric_value = 99 WHERE id = :id", snapshot_id),
        ("DELETE FROM metric_snapshots WHERE id = :id", snapshot_id),
        ("UPDATE provider_payloads SET payload = '{}' WHERE id = :id", metric_payload_id),
        (
            "UPDATE content_representations SET duration_seconds = 99 WHERE id = :id",
            representation.id,
        ),
        ("DELETE FROM content_representations WHERE id = :id", representation.id),
        (
            "UPDATE content_video_analyses SET duration_seconds = 99 WHERE id = :id",
            representation.video_analysis_id,
        ),
        ("DELETE FROM content_video_analyses WHERE id = :id", representation.video_analysis_id),
        ("UPDATE semantic_human_labels SET label = 'false' WHERE id = :id", first_label.id),
        ("DELETE FROM semantic_human_labels WHERE id = :id", first_label.id),
    ):
        async with db.sessions() as session:
            with pytest.raises(DBAPIError, match="immutable"):
                await session.execute(text(statement), {"id": row_id})
            await session.rollback()

    cutoff = max(datetime.now(UTC) + timedelta(hours=1), datetime(2026, 11, 1, tzinfo=UTC))
    builder = BuildPerformanceExampleManifest(db.sessions)
    first, second = await asyncio.gather(
        *(
            builder.execute(
                creator_id=creator_id,
                social_account_id=account_id,
                evaluation_cutoff=cutoff,
                metric_name="views",
                horizon=MetricHorizon.HOURS_24,
            )
            for _ in range(2)
        )
    )
    assert first.id == second.id and first.is_frozen
    examples = await PerformanceEvaluationReads(db.sessions).examples(creator_id, first.id)
    assert len(examples) == 1 and examples[0].label_snapshot_id == snapshot_id
    for statement in (
        "UPDATE performance_example_manifests SET example_count = 0 WHERE id = :id",
        "DELETE FROM performance_example_manifests WHERE id = :id",
        "UPDATE performance_examples SET missing_reason = NULL WHERE manifest_id = :id",
        "DELETE FROM performance_examples WHERE manifest_id = :id",
    ):
        async with db.sessions() as session:
            with pytest.raises(DBAPIError, match="immutable"):
                await session.execute(text(statement), {"id": first.id})
            await session.rollback()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_all_represented_level_one_rows_are_frozen_but_unreferenced_rows_remain_mutable(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id = uuid4()
    async with db.sessions() as session:
        session.add(Creator(id=creator_id, display_name="Level-1 provenance"))
        await session.commit()
    content_id, _ = await ingest(
        db,
        creator_id,
        "level-one-provenance",
        "content",
        datetime(2026, 9, 1, tzinfo=UTC),
        (),
    )
    async with db.sessions() as session:
        asset = ContentMediaAsset(
            content_item_id=content_id,
            acquisition_state=ContentMediaAcquisitionState.STORED,
            storage_key="level-one-provenance",
            media_kind=ContentMediaKind.VIDEO,
            content_type="video/mp4",
            byte_size=1,
            sha256="b" * 64,
        )
        session.add(asset)
        await session.flush()
        video = ContentVideoAnalysis(
            media_asset_id=asset.id,
            source_sha256=asset.sha256,
            schema_version=1,
            measurement_version=3,
            config_version="scene-0.30",
            status="observed",
            duration_seconds=Decimal(4),
            width=800,
            height=240,
            frame_rate="25/1",
            has_video_stream=True,
            has_audio_stream=False,
            cut_count=1,
        )
        audio = ContentAudioAnalysis(
            media_asset_id=asset.id,
            source_sha256=asset.sha256,
            schema_version=1,
            measurement_version=1,
            config_version="audio-1",
            status="no_audio",
        )
        ocr = ContentVisualOcrAnalysis(
            media_asset_id=asset.id,
            source_sha256=asset.sha256,
            schema_version=1,
            frame_sampling_version=1,
            ocr_version=1,
            ocr_runtime_id="test-runtime",
            ocr_config_version="test-config",
            language="en",
            status="observed",
        )
        transcript = ContentTranscript(
            media_asset_id=asset.id,
            origin="manual",
            language="en",
            text="hello",
            sha256="c" * 64,
        )
        unreferenced = ContentTranscript(
            media_asset_id=asset.id,
            origin="manual",
            language="fr",
            text="bonjour",
            sha256="d" * 64,
        )
        session.add_all((video, audio, ocr, transcript, unreferenced))
        await session.flush()
        cut = ContentVideoCut(video_analysis_id=video.id, ordinal=0, timestamp_seconds=Decimal(2))
        frame = ContentVisualOcrFrame(
            ocr_analysis_id=ocr.id,
            ordinal=0,
            requested_timestamp_seconds=Decimal(1),
            recognized_text="hello",
        )
        segment = ContentTranscriptSegment(
            transcript_id=transcript.id,
            ordinal=0,
            start_seconds=Decimal(0),
            end_seconds=Decimal(1),
            text="hello",
        )
        session.add_all((cut, frame, segment))
        await session.flush()
        session.add(
            ContentRepresentation(
                media_asset_id=asset.id,
                source_sha256=asset.sha256,
                schema_version=1,
                representation_version=1,
                input_sha256="e" * 64,
                video_analysis_id=video.id,
                audio_analysis_id=audio.id,
                ocr_analysis_id=ocr.id,
                transcript_id=transcript.id,
                duration_seconds=Decimal(4),
                evidence={"timeline": []},
            )
        )
        await session.commit()
        referenced = (
            ("content_video_analyses", video.id, "created_at = created_at"),
            ("content_audio_analyses", audio.id, "created_at = created_at"),
            ("content_visual_ocr_analyses", ocr.id, "created_at = created_at"),
            ("content_transcripts", transcript.id, "created_at = created_at"),
            ("content_video_cuts", cut.id, "ordinal = ordinal"),
            ("content_visual_ocr_frames", frame.id, "ordinal = ordinal"),
            ("content_transcript_segments", segment.id, "ordinal = ordinal"),
        )
        unreferenced_id = unreferenced.id
        parent_ids = (video.id, ocr.id, transcript.id)
    for table, row_id, update in referenced:
        for statement in (
            f"UPDATE {table} SET {update} WHERE id = :id",
            f"DELETE FROM {table} WHERE id = :id",
        ):
            async with db.sessions() as session:
                with pytest.raises(DBAPIError, match="represented Level-1 source is immutable"):
                    await session.execute(text(statement), {"id": row_id})
                await session.rollback()
    for statement, parent_id in (
        (
            "INSERT INTO content_video_cuts (id, video_analysis_id, ordinal, timestamp_seconds) "
            "VALUES (:id, :parent_id, 1, 3)",
            parent_ids[0],
        ),
        (
            "INSERT INTO content_visual_ocr_frames "
            "(id, ocr_analysis_id, ordinal, requested_timestamp_seconds, recognized_text) "
            "VALUES (:id, :parent_id, 1, 2, 'later')",
            parent_ids[1],
        ),
        (
            "INSERT INTO content_transcript_segments "
            "(id, transcript_id, ordinal, start_seconds, end_seconds, text) "
            "VALUES (:id, :parent_id, 1, 1, 2, 'later')",
            parent_ids[2],
        ),
    ):
        async with db.sessions() as session:
            with pytest.raises(DBAPIError, match="represented Level-1 source is immutable"):
                await session.execute(text(statement), {"id": uuid4(), "parent_id": parent_id})
            await session.rollback()
    async with db.sessions() as session:
        await session.execute(
            text("UPDATE content_transcripts SET text = 'updated' WHERE id = :id"),
            {"id": unreferenced_id},
        )
        await session.execute(
            text("DELETE FROM content_transcripts WHERE id = :id"),
            {"id": unreferenced_id},
        )
        await session.commit()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_existing_snapshot_becomes_unknown_after_additive_upgrade(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id = uuid4()
    async with db.sessions() as session:
        session.add(Creator(id=creator_id, display_name="legacy"))
        await session.commit()
    content_id, ids = await ingest(
        db,
        creator_id,
        "legacy-account",
        "legacy-content",
        datetime(2026, 9, 1, tzinfo=UTC),
        (("views", 12, timedelta(hours=24)),),
    )
    async with db.sessions() as session, session.begin():
        representation, annotation = await _semantic_pair(session, content_id)
        assert annotation is not None
    from historical_migration_copy import historical_copy

    async with historical_copy(db, "0034_decision_time_evaluation") as historical:
        with migration_url(historical.url):
            command.downgrade(alembic_config(), "0033_content_performance_associations")
            command.upgrade(alembic_config(), "head")
        async with historical.sessions() as session:
            available = await session.scalar(
                select(MetricSnapshot.metric_available_at).where(MetricSnapshot.id == ids[0])
            )
            assert available is None
            upgraded_rep = await session.get(ContentRepresentation, representation.id)
            upgraded_ann = await session.get(ContentSemanticAnnotation, annotation.id)
            assert upgraded_rep is not None and upgraded_rep.available_at is None
            assert upgraded_ann is not None and upgraded_ann.available_at is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_20_post_coverage_matrix_keeps_every_abstention(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id, account_id = uuid4(), uuid4()
    start = datetime(2026, 1, 1, tzinfo=UTC)
    cutoff = start + timedelta(days=21)
    async with db.sessions() as session:
        session.add(Creator(id=creator_id, display_name="coverage fixture"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=start,
            )
        )
        await session.flush()
        content_ids: list[UUID] = []
        for index in range(20):
            published = start + timedelta(days=index)
            item = ContentItem(
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=f"coverage-{index}",
                kind=ContentKind.SHORT_VIDEO,
                published_at=published,
                raw_payload={},
                fetched_at=published,
                created_at=published,
                updated_at=published,
            )
            session.add(item)
            await session.flush()
            content_ids.append(item.id)
            if index not in (5, 6, 7):
                observed = published + timedelta(hours=24)
                available = observed + timedelta(hours=1)
                payload = ProviderPayload(
                    platform=SocialPlatform.INSTAGRAM,
                    resource_type=ProviderResourceType.METRICS,
                    external_id=f"coverage-{index}",
                    social_account_id=account_id,
                    content_item_id=item.id,
                    payload_sha256=f"{index:064x}",
                    payload={},
                    fetched_at=available,
                )
                session.add(payload)
                await session.flush()
                if index in (2, 3):
                    await session.execute(
                        text(
                            "INSERT INTO metric_snapshots "
                            "(id, content_item_id, provider_payload_id, metric_name, metric_value, "
                            "observed_at, fetched_at, metric_available_at, created_at) "
                            "VALUES (:id, :item, :payload, 'views', :value, :observed, :fetched, "
                            "NULL, :created)"
                        ),
                        dict(
                            id=uuid4(),
                            item=item.id,
                            payload=payload.id,
                            value=10 + index,
                            observed=observed,
                            fetched=available,
                            created=available,
                        ),
                    )
                else:
                    session.add(
                        MetricSnapshot(
                            content_item_id=item.id,
                            provider_payload_id=payload.id,
                            metric_name="views",
                            metric_value=Decimal(10 + index),
                            observed_at=observed,
                            fetched_at=available,
                            metric_available_at=available,
                            created_at=available,
                        )
                    )
            if index in (11, 12):
                feature_time = published if index == 11 else published + timedelta(hours=1)
                asset = ContentMediaAsset(
                    content_item_id=item.id,
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key=f"coverage-{index}",
                    media_kind=ContentMediaKind.VIDEO,
                    content_type="video/mp4",
                    byte_size=1,
                    sha256=f"{index + 100:064x}",
                    created_at=feature_time,
                    updated_at=feature_time,
                )
                session.add(asset)
                await session.flush()
                video = ContentVideoAnalysis(
                    media_asset_id=asset.id,
                    source_sha256=asset.sha256,
                    schema_version=1,
                    measurement_version=3,
                    config_version="fixture",
                    status="observed",
                    duration_seconds=Decimal(4),
                    width=100,
                    height=100,
                    frame_rate="25/1",
                    has_video_stream=True,
                    has_audio_stream=False,
                    cut_count=0,
                    created_at=feature_time,
                )
                session.add(video)
                await session.flush()
                rep = ContentRepresentation(
                    media_asset_id=asset.id,
                    source_sha256=asset.sha256,
                    schema_version=1,
                    representation_version=1,
                    input_sha256=f"{index + 200:064x}",
                    video_analysis_id=video.id,
                    duration_seconds=Decimal(4),
                    evidence={"timeline": []},
                    created_at=feature_time,
                    available_at=feature_time,
                )
                session.add(rep)
                await session.flush()
                session.add(
                    ContentSemanticAnnotation(
                        representation_id=rep.id,
                        representation_fingerprint=f"{index + 300:064x}",
                        annotation_schema_version=1,
                        provider="fixture",
                        model="fixture",
                        runtime_version="1",
                        prompt_template_version=1,
                        config_version="1",
                        input_fingerprint=f"{index + 400:064x}",
                        identity_sha256=f"{index + 500:064x}",
                        output_fingerprint=f"{index + 600:064x}",
                        status="completed",
                        payload={
                            "content_summary": None,
                            "primary_topic": None,
                            "hook": {"present": False, "description": None, "evidence_refs": []},
                            "call_to_action": {
                                "present": False,
                                "description": None,
                                "evidence_refs": [],
                            },
                        },
                        created_at=feature_time,
                        available_at=feature_time,
                    )
                )
        await session.commit()
    rows = await build_coverage_report(
        creator_id=creator_id,
        social_account_id=account_id,
        evaluation_cutoff=cutoff,
        semantic_producer=SemanticProducer("fixture", "fixture", "1", "1"),
        session_factory=db.sessions,
    )
    assert len(rows) == 21
    views_24h = next(
        row for row in rows if row.metric_name == "views" and row.horizon == MetricHorizon.HOURS_24
    )
    assert (
        views_24h.total_posts,
        views_24h.matured_labels,
        views_24h.missing_labels,
        views_24h.as_of_baseline_available,
        views_24h.semantic_feature_available,
        views_24h.eligible_final_examples,
    ) == (20, 15, 5, 9, 1, 1)
    assert all(row.matured_labels == 0 for row in rows if row.metric_name != "views")
    assert all(row.matured_labels == 0 for row in rows if row.horizon != MetricHorizon.HOURS_24)
    other_rows = await build_coverage_report(
        creator_id=creator_id,
        social_account_id=account_id,
        evaluation_cutoff=cutoff,
        semantic_producer=SemanticProducer("fixture", "other-model", "1", "1"),
        session_factory=db.sessions,
    )
    assert all(row.semantic_feature_available == 0 for row in other_rows)
    builder = BuildPerformanceExampleManifest(db.sessions)
    reads = PerformanceEvaluationReads(db.sessions)
    first = await builder.execute(
        creator_id=creator_id,
        social_account_id=account_id,
        evaluation_cutoff=cutoff,
        semantic_producer=SemanticProducer("fixture", "fixture", "1", "1"),
    )
    examples = await reads.examples(creator_id, first.id)
    assert len(examples) == 20
    assert examples[11].annotation_id is not None
    assert examples[11].missing_reason is None
    assert examples[10].missing_reason == "unknown_legacy_availability"
    assert examples[11].baseline_id is not None
    assert examples[11].decision_time is not None
    assert examples[11].representation_id is not None
    await RecordSemanticHumanLabel(db.sessions).execute(
        creator_id=creator_id,
        label=HumanLabel(examples[11].representation_id, "hook.present", "false", "reviewer-1"),
    )
    await RecordSemanticHumanLabel(db.sessions).execute(
        creator_id=creator_id,
        label=HumanLabel(
            examples[11].representation_id,
            "primary_topic_agreement",
            "uncertain",
            "reviewer-1",
            annotation_id=examples[11].annotation_id,
        ),
    )
    semantic_report = await SemanticEvaluationReads(db.sessions).report(
        creator_id=creator_id, social_account_id=account_id
    )
    assert semantic_report.human_label_count == 2
    hook = next(row for row in semantic_report.binary if row.field == "hook.present")
    assert hook.covered_count == 1 and hook.accuracy == 1.0
    assert next(iter(semantic_report.topic_agreement_categories.values())) == {"uncertain": 1}
    async with db.sessions() as session:
        members = tuple(
            (
                await session.scalars(
                    select(AsOfPerformanceBaselineMember)
                    .where(AsOfPerformanceBaselineMember.baseline_id == examples[11].baseline_id)
                    .order_by(AsOfPerformanceBaselineMember.ordinal)
                )
            ).all()
        )
        assert len(members) == 5
        assert all(member.available_at <= examples[11].decision_time for member in members)
        assert all(member.published_at < examples[11].decision_time for member in members)
        payload_id = await session.scalar(
            select(ProviderPayload.id).where(ProviderPayload.external_id == "coverage-0")
        )
        assert payload_id is not None
        later = cutoff + timedelta(days=1)
        session.add(
            MetricSnapshot(
                content_item_id=content_ids[0],
                provider_payload_id=payload_id,
                metric_name="views",
                metric_value=Decimal(999),
                observed_at=start + timedelta(hours=24, minutes=30),
                fetched_at=later,
                metric_available_at=later,
                created_at=later,
            )
        )
        await session.commit()
    rebuilt = await builder.execute(
        creator_id=creator_id,
        social_account_id=account_id,
        evaluation_cutoff=cutoff,
        semantic_producer=SemanticProducer("fixture", "fixture", "1", "1"),
    )
    assert rebuilt.id == first.id
    assert (await reads.examples(creator_id, first.id))[11].baseline_id == examples[11].baseline_id
    async with db.sessions() as session:
        later = cutoff + timedelta(days=1)
        payload = ProviderPayload(
            platform=SocialPlatform.INSTAGRAM,
            resource_type=ProviderResourceType.METRICS,
            external_id="coverage-later-5",
            social_account_id=account_id,
            content_item_id=content_ids[5],
            payload_sha256="f" * 64,
            payload={},
            fetched_at=later,
        )
        session.add(payload)
        await session.flush()
        session.add(
            MetricSnapshot(
                content_item_id=content_ids[5],
                provider_payload_id=payload.id,
                metric_name="views",
                metric_value=Decimal(55),
                observed_at=start + timedelta(days=6),
                fetched_at=later,
                metric_available_at=later,
                created_at=later,
            )
        )
        await session.commit()
    later_manifest = await builder.execute(
        creator_id=creator_id,
        social_account_id=account_id,
        evaluation_cutoff=cutoff + timedelta(days=2),
        semantic_producer=SemanticProducer("fixture", "fixture", "1", "1"),
    )
    assert later_manifest.id != first.id
    assert examples[5].label_snapshot_id is None
    assert (await reads.examples(creator_id, later_manifest.id))[5].label_snapshot_id is not None
