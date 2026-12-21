"""Current-source creator recovery, real PostgreSQL transactions and locking."""

import asyncio
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update

from app.content.analysis_retry import RetryCurrentContentAnalysis, RetryOutcome
from app.content.models import ContentMediaAsset
from app.creators.workspace import WorkspaceContent
from app.infrastructure.persistence.analysis_execution import AnalysisExecution
from app.infrastructure.persistence.analysis_retry import SqlAlchemyAnalysisRetry
from app.infrastructure.persistence.media_analysis_artifacts import (
    SqlAlchemyMediaAnalysisRepository,
)
from app.infrastructure.persistence.media_source_fence import lock_media_slot
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.social.application.browser_connections import ConnectionActor
from app.workflows.analysis_status import AnalysisStatusInput
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from test_creator_workspace_integration import imported_context, reader
from test_creator_workspace_integration import mock_mode as mock_mode
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def failed_current(db: MigrationDatabase, failure: str = "transient"):
    actor, account = await imported_context(db)
    async with db.sessions.begin() as session:
        asset = await session.scalar(select(ContentMediaAsset).limit(1))
        assert asset is not None
        await session.execute(update(OutboxEvent).values(dispatched_at=func.clock_timestamp()))
    markers = AnalysisStatusActivities(db.sessions)
    data = AnalysisStatusInput("attempt-one", asset.id, "acquisition", "running", 1)
    await markers.record_analysis_execution(data)
    await markers.record_analysis_execution(replace(data, state="failed", failure_category=failure))
    item = next(
        i
        for i in (await reader(db).execute(actor)).content
        if i.content_id == asset.content_item_id
    )
    return actor, account, asset, item


async def retry(
    db: MigrationDatabase, actor: ConnectionActor, account: UUID, item: WorkspaceContent
):
    assert item.content_id and item.source_token
    return await RetryCurrentContentAnalysis(SqlAlchemyAnalysisRetry(db.sessions)).execute(
        actor.creator_id, account, item.content_id, item.source_token
    )


@pytest.mark.parametrize("failure", ["transient", "timeout", "canceled", "terminated"])
async def test_repeated_and_concurrent_clicks_preserve_attempts(
    isolated_migration_db: MigrationDatabase,
    failure: str,
) -> None:
    db = isolated_migration_db
    actor, account, asset, item = await failed_current(db, failure)
    assert item.retry_available
    results = await asyncio.gather(*(retry(db, actor, account, item) for _ in range(6)))
    assert sum(r.outcome == RetryOutcome.STARTED for r in results) == 1
    assert sum(r.outcome == RetryOutcome.ALREADY_IN_PROGRESS for r in results) == 5
    assert (await retry(db, actor, account, item)).outcome == RetryOutcome.ALREADY_IN_PROGRESS
    current = await reader(db).execute(actor)
    queued = next(i for i in current.content if i.content_id == item.content_id)
    assert queued.analysis_state == "queued" and not queued.retry_available
    async with db.sessions() as session:
        events = list(
            (
                await session.scalars(
                    select(OutboxEvent).where(
                        OutboxEvent.aggregate_id == asset.id, OutboxEvent.dispatched_at.is_(None)
                    )
                )
            ).all()
        )
        assert len(events) == 1 and events[0].payload["generation"] == 1
        assert events[0].payload["source_revision"] == 1
        old = await session.get(AnalysisExecution, "attempt-one")
        assert old and old.state == "failed" and old.failure_category == failure
    marker = AnalysisStatusActivities(db.sessions)
    await marker.record_analysis_execution(
        AnalysisStatusInput("attempt-two", asset.id, "acquisition", "running", 1, 1)
    )
    assert (await reader(db).execute(actor)).analysis.running_count == 1
    # A late old terminal observation cannot supersede generation 1.
    await marker.record_analysis_execution(
        AnalysisStatusInput("late-old-run", asset.id, "acquisition", "failed", 1, 0, "timeout")
    )
    assert (await reader(db).execute(actor)).analysis.running_count == 1


@pytest.mark.parametrize("failure", ["invalid", "security", "stale", "unknown"])
async def test_permanent_and_unclassified_failures_stay_parked(
    isolated_migration_db: MigrationDatabase,
    failure: str,
) -> None:
    db = isolated_migration_db
    actor, account, _, item = await failed_current(db, failure)
    assert not item.retry_available
    assert (await retry(db, actor, account, item)).outcome == RetryOutcome.NOT_RETRYABLE


async def test_rollback_and_foreign_content(isolated_migration_db: MigrationDatabase) -> None:
    db = isolated_migration_db
    actor, account, asset, item = await failed_current(db)
    assert (
        await retry(db, replace(actor, creator_id=uuid4()), account, item)
    ).outcome == RetryOutcome.NOT_FOUND
    service = SqlAlchemyAnalysisRetry(db.sessions)
    async with db.sessions() as session:
        assert item.content_id and item.source_token
        result = await service.in_session(
            session, actor.creator_id, account, item.content_id, item.source_token
        )
        assert result.outcome == RetryOutcome.STARTED
        await session.rollback()
    async with db.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.aggregate_id == asset.id, OutboxEvent.dispatched_at.is_(None))
            )
            == 0
        )
    assert (await retry(db, actor, account, item)).outcome == RetryOutcome.STARTED


async def test_source_rotates_while_retry_waits(isolated_migration_db: MigrationDatabase) -> None:
    db = isolated_migration_db
    actor, account, asset, item = await failed_current(db)
    async with db.sessions.begin() as session:
        await lock_media_slot(session, asset.content_item_id)
        request = asyncio.create_task(retry(db, actor, account, item))
        await asyncio.sleep(0.1)
        await session.execute(
            update(ContentMediaAsset)
            .where(ContentMediaAsset.id == asset.id)
            .values(source_revision=2, source_url="https://media.example.invalid/B.mp4")
        )
    assert (await request).outcome == RetryOutcome.STALE
    assert (await retry(db, actor, account, item)).outcome == RetryOutcome.STALE
    current = next(
        i for i in (await reader(db).execute(actor)).content if i.content_id == item.content_id
    )
    assert current.analysis_state == "waiting" and not current.retry_available


async def test_complete_and_running_noop(isolated_migration_db: MigrationDatabase) -> None:
    from app.dev.workspace_fixture import transition_fixture

    db = isolated_migration_db
    actor, account, _, item = await failed_current(db)
    await transition_fixture(account, "completed", sessions=db.sessions)
    current = next(
        i for i in (await reader(db).execute(actor)).content if i.content_id == item.content_id
    )
    assert (await retry(db, actor, account, current)).outcome == RetryOutcome.ALREADY_COMPLETE
    assert not current.retry_available


async def stored_failure(db: MigrationDatabase):
    from app.content.models import ContentMediaAcquisitionState
    from app.workflows.media_outbox import enqueue_video_analyses
    from test_media_analysis_artifacts_integration import audio_input

    actor, account, asset, _ = await failed_current(db)
    async with db.sessions.begin() as session:
        await session.execute(
            update(ContentMediaAsset)
            .where(ContentMediaAsset.id == asset.id)
            .values(
                acquisition_state=ContentMediaAcquisitionState.STORED,
                storage_key="development-synthetic-retry",
                content_type="video/mp4",
                byte_size=1,
                sha256="a" * 64,
            )
        )
        enqueue_video_analyses(session, asset.id)
    async with db.sessions.begin() as session:
        audio = await SqlAlchemyMediaAnalysisRepository(session).persist_audio(
            replace(audio_input(asset.id), config_version="first-audio-samples-silence-50db-0.25s")
        )
    async with db.sessions.begin() as session:
        await session.execute(update(OutboxEvent).values(dispatched_at=func.clock_timestamp()))
    markers = AnalysisStatusActivities(db.sessions)
    await markers.record_analysis_execution(
        AnalysisStatusInput("video-failed", asset.id, "video", "failed", 1, 0, "transient")
    )
    item = next(
        i
        for i in (await reader(db).execute(actor)).content
        if i.content_id == asset.content_item_id
    )
    assert item.retry_available
    return actor, account, asset, item, audio


async def test_stored_local_retry_reuses_audio_and_standard_assembly(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from app.content.models import ContentAudioAnalysis, ContentRepresentation
    from app.infrastructure.persistence.representation_assembly import (
        DispatchRepresentationAssembly,
    )
    from app.social.models import SocialConnection, SocialConnectionStatus
    from app.workflows.outbox import ContentPageSyncOutboxDispatcher
    from test_media_analysis_artifacts_integration import video_input

    db = isolated_migration_db
    actor, account, asset, item, audio = await stored_failure(db)
    async with db.sessions.begin() as session:
        await session.execute(update(SocialConnection).values(status=SocialConnectionStatus.ERROR))
    assert (await retry(db, actor, account, item)).outcome == RetryOutcome.STARTED
    async with db.sessions() as session:
        events = list(
            (
                await session.scalars(
                    select(OutboxEvent).where(OutboxEvent.dispatched_at.is_(None))
                )
            ).all()
        )
        assert [e.event_type for e in events] == ["media.video_measurement.requested"]
        assert await session.get(ContentAudioAnalysis, audio.id) is not None
    async with db.sessions.begin() as session:
        await SqlAlchemyMediaAnalysisRepository(session).persist_video(
            video_input(asset.id, version=3)
        )

    class NoPage:
        async def start(self, data: object) -> str:
            raise AssertionError("No provider work")

    dispatcher = ContentPageSyncOutboxDispatcher(
        NoPage(),
        session_factory=db.sessions,
        representation_assembly=DispatchRepresentationAssembly(db.sessions),
    )
    assert await dispatcher.dispatch_once()
    projection = await reader(db).execute(actor)
    current = next(i for i in projection.content if i.content_id == item.content_id)
    assert current.analysis_state == "completed" and not current.retry_available
    assert projection.results.decision is None
    async with db.sessions() as session:
        row = await session.scalar(
            select(ContentRepresentation).where(ContentRepresentation.media_asset_id == asset.id)
        )
        assert row and row.audio_analysis_id == audio.id


async def test_invalid_assembly_is_not_requeued(isolated_migration_db: MigrationDatabase) -> None:
    from app.infrastructure.persistence.representation_assembly import (
        DispatchRepresentationAssembly,
    )
    from app.workflows.outbox import ContentPageSyncOutboxDispatcher
    from test_media_analysis_artifacts_integration import video_input

    db = isolated_migration_db
    actor, account, asset, _, _ = await stored_failure(db)
    data = video_input(asset.id, version=3)
    # Stage 9-invalid timeline; Level-1 persistence itself accepts the canonical facts.
    data = replace(data, cuts=replace(data.cuts, cut_timestamps_seconds=("1", "999")))
    async with db.sessions.begin() as session:
        await SqlAlchemyMediaAnalysisRepository(session).persist_video(data)

    class NoPage:
        async def start(self, data: object) -> str:
            raise AssertionError("No provider work")

    dispatcher = ContentPageSyncOutboxDispatcher(
        NoPage(),
        session_factory=db.sessions,
        representation_assembly=DispatchRepresentationAssembly(db.sessions),
    )
    assert not await dispatcher.dispatch_once()
    current = next(
        i
        for i in (await reader(db).execute(actor)).content
        if i.content_id == asset.content_item_id
    )
    assert current.analysis_state == "failed" and not current.retry_available
    assert (await retry(db, actor, account, current)).outcome == RetryOutcome.NOT_RETRYABLE


async def test_retry_fact_write_checks_pinned_revision_and_hash(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from app.content.media_analysis_artifacts import MediaAnalysisSourceChangedError
    from app.content.models import ContentVideoAnalysis
    from test_media_analysis_artifacts_integration import video_input

    db = isolated_migration_db
    _, _, asset, _, _ = await stored_failure(db)
    data = replace(video_input(asset.id, version=3), source_revision=1)
    for changed in (
        replace(data, source_revision=2),
        replace(data, source_sha256="b" * 64),
    ):
        with pytest.raises(MediaAnalysisSourceChangedError):
            async with db.sessions.begin() as session:
                await SqlAlchemyMediaAnalysisRepository(session).persist_video(changed)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentVideoAnalysis)) == 0
    async with db.sessions.begin() as session:
        await SqlAlchemyMediaAnalysisRepository(session).persist_video(data)
