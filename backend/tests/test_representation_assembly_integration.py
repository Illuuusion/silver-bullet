"""Stage 16D: actual PostgreSQL transactions, concurrency and durable local dispatch."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import event, func, select, text, update

from app.content.models import (
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentRepresentation,
)
from app.content.representation_assembly import RepresentationAssemblyInput
from app.content.transcripts import GeneratedTranscriptInput, TranscriptSegmentV1
from app.infrastructure.persistence.content_transcripts import SqlAlchemyContentTranscriptRepository
from app.infrastructure.persistence.media_analysis_artifacts import (
    SqlAlchemyMediaAnalysisRepository,
)
from app.infrastructure.persistence.representation_assembly import (
    REPRESENTATION_ASSEMBLY_REQUESTED,
    DispatchRepresentationAssembly,
    ensure_representation_assembly,
)
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.workflows.outbox import ContentPageSyncOutboxDispatcher
from test_creator_workspace_integration import imported_context, reader
from test_creator_workspace_integration import mock_mode as mock_mode
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    audio_input,
    ocr_input,
    video_input,
)
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class NoProviderWork:
    async def start(self, data: object) -> str:
        raise AssertionError("No provider workflow belongs to assembly")


def dispatcher(db: MigrationDatabase) -> ContentPageSyncOutboxDispatcher:
    return ContentPageSyncOutboxDispatcher(
        NoProviderWork(),
        session_factory=db.sessions,
        representation_assembly=DispatchRepresentationAssembly(db.sessions),
    )


async def source(db: MigrationDatabase):
    actor, account = await imported_context(db)
    async with db.sessions.begin() as session:
        asset = await session.scalar(select(ContentMediaAsset).limit(1).with_for_update())
        assert asset is not None
        asset.acquisition_state = ContentMediaAcquisitionState.STORED
        asset.sha256, asset.storage_key = "a" * 64, "development-synthetic-fixture/16d"
        asset.content_type, asset.byte_size = "video/mp4", 1
        await session.execute(update(OutboxEvent).values(dispatched_at=func.clock_timestamp()))
        asset_id, item_id = asset.id, asset.content_item_id
    return actor, account, asset_id, item_id


async def ready(db: MigrationDatabase, asset_id: UUID) -> None:
    async with db.sessions.begin() as session:
        await SqlAlchemyMediaAnalysisRepository(session).persist_video(
            video_input(asset_id, version=3)
        )


async def intents(db: MigrationDatabase) -> list[RepresentationAssemblyInput]:
    async with db.sessions() as session:
        rows = await session.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.event_type == REPRESENTATION_ASSEMBLY_REQUESTED)
            .order_by(OutboxEvent.created_at, OutboxEvent.id)
        )
        return [
            RepresentationAssemblyInput.model_validate_json(json.dumps(r.payload)) for r in rows
        ]


async def representations(db: MigrationDatabase) -> list[ContentRepresentation]:
    async with db.sessions() as session:
        return list((await session.scalars(select(ContentRepresentation))).all())


async def test_waiting_atomic_handoff_optional_absence_and_read_only_get(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    actor, _, asset_id, _ = await source(db)
    async with db.sessions.begin() as session:
        assert (await ensure_representation_assembly(session, asset_id)).status == "NOT_READY"
    assert not await intents(db) and not await representations(db)
    assert (await reader(db).execute(actor)).analysis.waiting_count == 4
    await ready(db, asset_id)
    assert len(await intents(db)) == 1 and not await representations(db)
    # GET observes the durable queue; it cannot invoke the builder or dispatch it.
    assert (await reader(db).execute(actor)).analysis.queued_count == 1
    assert not await representations(db)
    assert await dispatcher(db).dispatch_once()
    (row,) = await representations(db)
    assert row.transcript_id is row.audio_analysis_id is row.ocr_analysis_id is None
    assert row.evidence["transcript"] == {"status": "not_available"}
    assert row.available_at is not None and row.source_sha256 == "a" * 64
    projection = await reader(db).execute(actor)
    assert projection.analysis.completed_count == 1
    assert not projection.results.decision_available


async def test_concurrent_ensure_workers_lost_ack_and_retry(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    _, _, asset_id, _ = await source(db)
    await ready(db, asset_id)

    async def ensure() -> None:
        async with db.sessions.begin() as session:
            await ensure_representation_assembly(session, asset_id)

    await asyncio.gather(*(ensure() for _ in range(8)))
    assert len(await intents(db)) == 1
    (data,) = await intents(db)
    # Two processes can act on the same identity after lease/ack loss.
    results = await asyncio.gather(
        *(DispatchRepresentationAssembly(db.sessions).start(data) for _ in range(4))
    )
    assert len({r.representation_id for r in results}) == 1
    (row,) = await representations(db)
    deliveries = await asyncio.gather(*(dispatcher(db).dispatch_once() for _ in range(4)))
    assert sum(deliveries) == 1  # worker restarted before acknowledgement; lease coalesces delivery
    assert (await representations(db))[0].id == row.id
    await ensure()
    assert len(await intents(db)) == len(await representations(db)) == 1


async def test_dispatcher_crash_lease_recovery(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    _, _, asset_id, _ = await source(db)
    await ready(db, asset_id)
    crashed = ContentPageSyncOutboxDispatcher(
        NoProviderWork(),
        session_factory=db.sessions,
        claim_ttl=timedelta(seconds=-1),
        representation_assembly=DispatchRepresentationAssembly(db.sessions),
    )
    claimed = await crashed._claim_next()  # pyright: ignore[reportPrivateUsage]
    assert claimed is not None  # process stops with a persisted, unacknowledged claim
    assert await dispatcher(db).dispatch_once()
    assert len(await representations(db)) == 1


async def test_source_rotates_while_builder_waits_for_asset_lock(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    _, _, asset_id, _ = await source(db)
    await ready(db, asset_id)
    (data,) = await intents(db)
    attempting_lock = asyncio.Event()

    def observed(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _many: object,
    ) -> None:
        if "content_media_assets" in statement and "FOR UPDATE" in statement:
            attempting_lock.set()

    async with db.sessions.begin() as session:
        asset = await session.get(ContentMediaAsset, asset_id, with_for_update=True)
        assert asset is not None
        event.listen(db.engine.sync_engine, "before_cursor_execute", observed)
        task = asyncio.create_task(DispatchRepresentationAssembly(db.sessions).start(data))
        try:
            await asyncio.wait_for(attempting_lock.wait(), 5)
            asset.source_revision += 1
            asset.sha256 = "b" * 64
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", observed)
    assert (await task).status == "STALE"
    assert not await representations(db)


async def test_artifact_rollback_has_no_orphan_intent(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    _, _, asset_id, _ = await source(db)
    async with db.sessions() as session:
        await SqlAlchemyMediaAnalysisRepository(session).persist_video(
            video_input(asset_id, version=3)
        )
        assert (
            await session.scalar(
                select(OutboxEvent.id).where(
                    OutboxEvent.event_type == REPRESENTATION_ASSEMBLY_REQUESTED
                )
            )
            is not None
        )
        await session.rollback()
    assert not await intents(db)
    async with db.sessions.begin() as session:
        assert (await ensure_representation_assembly(session, asset_id)).status == "NOT_READY"
    await ready(db, asset_id)
    assert len(await intents(db)) == 1
    assert await dispatcher(db).dispatch_once()


async def test_concurrent_transcript_frames_and_assembly_preserve_immutable_inputs(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    _, _, asset_id, item_id = await source(db)
    await ready(db, asset_id)
    (original_intent,) = await intents(db)

    async def transcript() -> None:
        async with db.sessions.begin() as session:
            await SqlAlchemyContentTranscriptRepository(session).register_generated(
                GeneratedTranscriptInput(
                    asset_id=asset_id,
                    stt_version=1,
                    model_id="test",
                    config_version="test",
                    language="en",
                    text="Hello",
                    segments=(
                        TranscriptSegmentV1(
                            ordinal=0,
                            start_seconds=Decimal(0),
                            end_seconds=Decimal(1),
                            text="Hello",
                        ),
                    ),
                ),
                "b" * 64,
            )

    async def frames() -> None:
        async with db.sessions.begin() as session:
            await SqlAlchemyMediaAnalysisRepository(session).persist_ocr(
                ocr_input(asset_id, item_id)
            )

    original, _, _ = await asyncio.gather(
        DispatchRepresentationAssembly(db.sessions).start(original_intent), transcript(), frames()
    )
    assert original.representation_id is not None
    old = next(r for r in await representations(db) if r.id == original.representation_id)
    old_evidence = old.evidence
    async with db.sessions.begin() as session:
        await SqlAlchemyMediaAnalysisRepository(session).persist_audio(
            replace(audio_input(asset_id), config_version="first-audio-samples-silence-50db-0.25s")
        )
    while await dispatcher(db).dispatch_once():
        pass
    rows = await representations(db)
    assert len({r.input_sha256 for r in rows}) == len(rows) == 4
    assert next(r for r in rows if r.id == old.id).evidence == old_evidence
    assert old.transcript_id is old.ocr_analysis_id is old.audio_analysis_id is None
    assert any(r.transcript_id and r.ocr_analysis_id and r.audio_analysis_id for r in rows)
    # Repeated optional completion and ensure do not produce more intents/artifacts.
    await asyncio.gather(transcript(), frames())
    assert len(await intents(db)) == 4


async def test_source_revision_change_fences_delayed_assembly_and_source_b_completes(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    actor, _, asset_id, _ = await source(db)
    await ready(db, asset_id)
    (data,) = await intents(db)
    async with db.sessions.begin() as session:
        asset = await session.get(ContentMediaAsset, asset_id, with_for_update=True)
        assert asset is not None
        asset.source_revision += 1
        asset.sha256 = "b" * 64
    result = await DispatchRepresentationAssembly(db.sessions).start(data)
    assert result.status == "STALE" and not await representations(db)
    assert (await reader(db).execute(actor)).analysis.queued_count == 0
    async with db.sessions.begin() as session:
        await SqlAlchemyMediaAnalysisRepository(session).persist_video(
            replace(video_input(asset_id, version=3), source_sha256="b" * 64)
        )
    while await dispatcher(db).dispatch_once():
        pass
    (row,) = await representations(db)
    assert row.source_sha256 == "b" * 64
    assert (await reader(db).execute(actor)).analysis.completed_count == 1


async def test_complete_a_replacement_b_hides_old_completion_and_preserves_a(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    actor, _, asset_id, item_id = await source(db)
    await ready(db, asset_id)
    (data,) = await intents(db)
    await dispatcher(db).dispatch_once()
    (old,) = await representations(db)
    async with db.sessions.begin() as session:
        replacement = ContentMediaAsset(
            content_item_id=item_id,
            media_kind="video",
            source_revision=1,
            acquisition_state="stored",
            storage_key="development-synthetic-fixture/B",
            sha256="b" * 64,
            byte_size=1,
            content_type="video/mp4",
            created_at=datetime.now(UTC) + timedelta(seconds=1),
        )
        session.add(replacement)
        await session.flush()
        replacement_id = replacement.id
    assert (await reader(db).execute(actor)).analysis.completed_count == 0
    assert (await DispatchRepresentationAssembly(db.sessions).start(data)).status == "STALE"
    async with db.sessions.begin() as session:
        await SqlAlchemyMediaAnalysisRepository(session).persist_video(
            replace(video_input(replacement_id, version=3), source_sha256="b" * 64)
        )
    assert await dispatcher(db).dispatch_once()
    rows = await representations(db)
    assert len(rows) == 2 and any(r.id == old.id and r.evidence == old.evidence for r in rows)
    assert (await reader(db).execute(actor)).analysis.completed_count == 1


async def test_invalid_facts_park_safely_and_transient_error_retries(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_migration_db
    actor, _, asset_id, _ = await source(db)
    await ready(db, asset_id)
    local = dispatcher(db)
    original = DispatchRepresentationAssembly.start

    async def unavailable(self: DispatchRepresentationAssembly, data: RepresentationAssemblyInput):
        raise ConnectionError("temporary database outage")

    monkeypatch.setattr(DispatchRepresentationAssembly, "start", unavailable)
    assert not await local.dispatch_once()
    assert not await representations(db)
    monkeypatch.setattr(DispatchRepresentationAssembly, "start", original)
    async with db.sessions.begin() as session:
        await session.execute(update(OutboxEvent).values(available_at=func.clock_timestamp()))
    assert await dispatcher(db).dispatch_once()
    assert len(await representations(db)) == 1
    # Builder rejects invalid segment provenance; the optional arrival creates a
    # new immutable input set instead of modifying the valid earlier representation.
    async with db.sessions.begin() as session:
        await SqlAlchemyContentTranscriptRepository(session).register_generated(
            GeneratedTranscriptInput(
                asset_id=asset_id,
                stt_version=1,
                model_id="test",
                config_version="test",
                language="en",
                text="Invalid",
                segments=(
                    TranscriptSegmentV1(
                        ordinal=0,
                        start_seconds=Decimal(20),
                        end_seconds=Decimal(21),
                        text="Invalid",
                    ),
                ),
            ),
            "c" * 64,
        )
    assert not await dispatcher(db).dispatch_once()
    async with db.sessions() as session:
        error = await session.scalar(
            select(OutboxEvent.last_error).where(
                OutboxEvent.event_type == REPRESENTATION_ASSEMBLY_REQUESTED,
                OutboxEvent.dispatched_at.is_(None),
            )
        )
    assert error == "permanent:invalid_prerequisites"
    assert len(await representations(db)) == 1
    projection = await reader(db).execute(actor)
    assert projection.analysis.completed_count == 0 and projection.analysis.failed_count == 1


async def test_first_assembly_validation_failure_is_honestly_failed(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    actor, _, asset_id, _ = await source(db)
    async with db.sessions.begin() as session:
        await SqlAlchemyContentTranscriptRepository(session).register_generated(
            GeneratedTranscriptInput(
                asset_id=asset_id,
                stt_version=1,
                model_id="test",
                config_version="test",
                language="en",
                text="Invalid",
                segments=(
                    TranscriptSegmentV1(
                        ordinal=0,
                        start_seconds=Decimal(20),
                        end_seconds=Decimal(21),
                        text="Invalid",
                    ),
                ),
            ),
            "c" * 64,
        )
    assert not await intents(db)  # optional facts cannot substitute for required video
    await ready(db, asset_id)
    assert not await dispatcher(db).dispatch_once()
    projection = await reader(db).execute(actor)
    assert projection.analysis.failed_count == 1 and projection.analysis.waiting_count == 3
    assert projection.analysis.completed_count == 0 and not await representations(db)
    assert (
        next(c for c in projection.content if c.analysis_state == "failed").failure_category
        == "analysis"
    )
    assert "Invalid" not in projection.model_dump_json()


async def test_corrected_input_recovers_parked_work_without_reopening_history(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    actor, _, asset_id, _ = await source(db)
    await ready(db, asset_id)
    assert await dispatcher(db).dispatch_once()
    (historical,) = await representations(db)
    original_evidence = historical.evidence

    async def register(version: int, end: str) -> None:
        async with db.sessions.begin() as session:
            await SqlAlchemyContentTranscriptRepository(session).register_generated(
                GeneratedTranscriptInput(
                    asset_id=asset_id,
                    stt_version=version,
                    model_id="fixture",
                    config_version="fixture",
                    language="en",
                    text="fixture",
                    segments=(
                        TranscriptSegmentV1(
                            ordinal=0,
                            start_seconds=Decimal(0),
                            end_seconds=Decimal(end),
                            text="fixture",
                        ),
                    ),
                ),
                "c" * 64,
            )

    await register(1, "11.930")
    from app.content.models import ContentTranscript, ContentTranscriptSegment

    async with db.sessions() as session:
        invalid_transcript = await session.scalar(
            select(ContentTranscript).where(ContentTranscript.media_asset_id == asset_id)
        )
        assert invalid_transcript is not None
        invalid_id = invalid_transcript.id
        invalid_sha = invalid_transcript.sha256
    assert not await dispatcher(db).dispatch_once()
    projection = await reader(db).execute(actor)
    assert projection.analysis.completed_count == 0
    assert projection.analysis.failed_count == 1 and projection.analysis.queued_count == 0
    assert projection.state != "ready_for_results"
    async with db.sessions() as session:
        parked = await session.scalar(
            select(OutboxEvent.id).where(
                OutboxEvent.event_type == REPRESENTATION_ASSEMBLY_REQUESTED,
                OutboxEvent.last_error == "permanent:invalid_prerequisites",
            )
        )
    assert parked
    # A genuinely corrected producer version triggers the supported canonical hook.
    await register(2, "10.125")
    await register(2, "10.125")
    assert await dispatcher(db).dispatch_once()
    projection = await reader(db).execute(actor)
    assert projection.analysis.completed_count == 1
    rows = await representations(db)
    assert len(rows) == 2
    assert next(row for row in rows if row.id == historical.id).evidence == original_evidence
    from app.infrastructure.persistence.content_representations import (
        select_current_representations,
    )

    async with db.sessions() as session:
        asset = await session.get(ContentMediaAsset, asset_id)
        assert asset is not None
        selected = await select_current_representations(session, [asset.content_item_id])
        current = selected[asset.content_item_id][1]
        assert current is not None and current.id != historical.id
        parked_row = await session.get(OutboxEvent, parked)
        assert parked_row is not None
        assert parked_row.last_error == "permanent:invalid_prerequisites"
        preserved = await session.get(ContentTranscript, invalid_id)
        assert preserved is not None and preserved.sha256 == invalid_sha
        assert preserved.stt_version == 1
        assert await session.scalar(
            select(ContentTranscriptSegment.end_seconds).where(
                ContentTranscriptSegment.transcript_id == invalid_id
            )
        ) == Decimal("11.930")
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ContentTranscript)
                .where(ContentTranscript.media_asset_id == asset_id)
            )
            == 2
        )
    assert len(await intents(db)) == 3


async def test_ocr_v2_supersedes_v1_without_losing_history(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    actor, _, asset_id, item_id = await source(db)
    await ready(db, asset_id)
    assert await dispatcher(db).dispatch_once()
    async with db.sessions.begin() as session:
        await SqlAlchemyMediaAnalysisRepository(session).persist_ocr(ocr_input(asset_id, item_id))
    assert await dispatcher(db).dispatch_once()
    assert (await reader(db).execute(actor)).analysis.completed_count == 1
    old_rows = {row.id: row.evidence for row in await representations(db)}
    newer = ocr_input(asset_id, item_id)
    newer = replace(newer, result=replace(newer.result, frame_sampling_version=2))
    async with db.sessions.begin() as session:
        await SqlAlchemyMediaAnalysisRepository(session).persist_ocr(newer)
        await SqlAlchemyMediaAnalysisRepository(session).persist_ocr(newer)
    pending = await reader(db).execute(actor)
    assert pending.analysis.completed_count == 0 and pending.analysis.queued_count == 1
    assert await dispatcher(db).dispatch_once()
    assert (await reader(db).execute(actor)).analysis.completed_count == 1
    rows = await representations(db)
    assert len(rows) == 3
    assert all(row.evidence == old_rows[row.id] for row in rows if row.id in old_rows)
    assert len(await intents(db)) == 3


async def test_four_item_workspace_counts_only_current_representations(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from app.dev.workspace_fixture import transition_fixture

    db = isolated_migration_db
    actor, account = await imported_context(db)
    await transition_fixture(account, "completed", sessions=db.sessions)
    assert (await reader(db).execute(actor)).analysis.completed_count == 4
    historical = {row.id: row.evidence for row in await representations(db)}

    async def credentials() -> tuple[object, ...]:
        async with db.sessions() as session:
            return tuple(
                [
                    await session.scalar(
                        text(
                            "SELECT md5(coalesce("
                            "string_agg(to_jsonb(t)::text, '' ORDER BY id), '')) "
                            f"FROM {table} t"
                        )
                    )
                    for table in (
                        "social_connections",
                        "vault_secrets",
                        "auth_identities",
                        "user_sessions",
                    )
                ]
            )

    preserved_credentials = await credentials()
    async with db.sessions.begin() as session:
        asset = await session.scalar(select(ContentMediaAsset).limit(1))
        assert asset is not None
        asset_id = asset.id
        await SqlAlchemyContentTranscriptRepository(session).register_generated(
            GeneratedTranscriptInput(
                asset_id=asset_id,
                stt_version=1,
                model_id="fixture",
                config_version="fixture",
                language="en",
                text="fixture",
                segments=(
                    TranscriptSegmentV1(
                        ordinal=0,
                        start_seconds=Decimal(0),
                        end_seconds=Decimal("5.804717"),
                        text="fixture",
                    ),
                ),
            ),
            "c" * 64,
        )
    assert not await dispatcher(db).dispatch_once()
    partial = await reader(db).execute(actor)
    assert partial.analysis.completed_count == 3 and partial.analysis.failed_count == 1
    assert partial.state == "partially_analyzed"
    assert partial.analysis.queued_count == 0
    failed_item = next(item for item in partial.content if item.analysis_state == "failed")
    assert not failed_item.representation_available and not failed_item.retry_available
    assert partial.connection.state == "connected"

    # Optional OCR failure on a successful sibling is independent of mandatory STT.
    from app.workflows.analysis_status import AnalysisStatusInput
    from app.workflows.analysis_status_activities import AnalysisStatusActivities

    async with db.sessions() as session:
        sibling = await session.scalar(
            select(ContentMediaAsset).where(ContentMediaAsset.id != asset_id)
        )
        assert sibling is not None
    await AnalysisStatusActivities(db.sessions).record_analysis_execution(
        AnalysisStatusInput(
            "optional-ocr-failure", sibling.id, "ocr", "failed", 1, failure_category="invalid"
        )
    )
    assert (await reader(db).execute(actor)).analysis.completed_count == 3

    from app.decision.refresh import DecisionRefreshInput, RefreshStatus
    from app.infrastructure.persistence.content_representations import (
        select_current_representations,
    )
    from app.infrastructure.persistence.decision_refresh import DispatchDecisionRefresh
    from test_decision_refresh_integration import DeterministicProvider

    provider = DeterministicProvider(db)
    result = await DispatchDecisionRefresh(db.sessions, provider).start(
        DecisionRefreshInput(account_id=account)
    )
    assert result.status == RefreshStatus.COMPLETED
    context = provider.contexts[0]
    refs = {row.representation_ref.id for row in context.recent_content if row.representation_ref}
    assert failed_item.content_id is not None
    async with db.sessions() as session:
        ids = [item.content_id for item in partial.content if item.content_id is not None]
        current = await select_current_representations(session, ids)
    assert refs == {rep.id for _, rep in current.values() if rep is not None}
    assert len(refs) == 3 and current[failed_item.content_id][1] is None
    assert not context.performance_evidence and not context.association_evidence
    from app.infrastructure.persistence.decisions import DecisionRow

    async with db.sessions() as session:
        decision = await session.scalar(select(DecisionRow))
        assert decision is not None and context.decision_at <= decision.generated_at
    available = await reader(db).execute(actor)
    assert available.state == "partially_analyzed" and available.results.decision_available
    assert available.next_action == "view_results"
    assert await credentials() == preserved_credentials
    async with db.sessions.begin() as session:
        await SqlAlchemyContentTranscriptRepository(session).register_generated(
            GeneratedTranscriptInput(
                asset_id=asset_id,
                stt_version=2,
                model_id="fixture",
                config_version="fixture",
                language="en",
                text="fixture",
                segments=(
                    TranscriptSegmentV1(
                        ordinal=0, start_seconds=Decimal(0), end_seconds=Decimal(4), text="fixture"
                    ),
                ),
            ),
            "c" * 64,
        )
    assert await dispatcher(db).dispatch_once()
    complete = await reader(db).execute(actor)
    assert complete.analysis.completed_count == 4
    assert complete.state == "analysis_complete" and not complete.results.decision_available
    rows = await representations(db)
    assert len(rows) == 5
    assert all(row.evidence == historical[row.id] for row in rows if row.id in historical)
