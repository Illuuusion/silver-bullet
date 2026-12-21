"""Recovery handoff pins, all producer fences and unchanged historical writes."""

import asyncio
from dataclasses import replace
from hashlib import sha256

import pytest
from sqlalchemy import func, select, update

from app.content.analysis_retry import AnalysisRecoveryContext
from app.content.media_acquisition import (
    AcquireContentMediaAsset,
    AcquireContentMediaAssetInput,
    StaleMediaReferenceError,
)
from app.content.media_analysis_artifacts import MediaAnalysisSourceChangedError
from app.content.media_assets import ContentMediaAsset as CanonicalMediaAsset
from app.content.media_assets import RegisterContentMediaAssetInput
from app.content.models import (
    ContentAudioAnalysis,
    ContentMediaAsset,
    ContentTranscript,
    ContentVideoAnalysis,
    ContentVisualOcrAnalysis,
)
from app.content.transcripts import GeneratedTranscriptInput, RegisterContentTranscriptInput
from app.infrastructure.persistence.content_media_asset_uow import (
    SqlAlchemyContentMediaAssetUnitOfWork,
)
from app.infrastructure.persistence.content_media_assets import (
    SqlAlchemyContentMediaAssetRepository,
)
from app.infrastructure.persistence.content_transcripts import SqlAlchemyContentTranscriptRepository
from app.infrastructure.persistence.media_analysis_artifacts import (
    SqlAlchemyMediaAnalysisRepository,
)
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.social.application.browser_connections import ConnectionActor
from app.workflows.audio_measurement import AudioMeasurementWorkflowInput
from app.workflows.content_transcription import ContentTranscriptionWorkflowInput
from app.workflows.media_acquisition_activities import MediaAcquisitionActivities
from app.workflows.media_measurement import MediaMeasurementWorkflowInput
from app.workflows.media_outbox import MEDIA_ACQUISITION_REQUESTED, MEDIA_EVENT_TYPES
from app.workflows.outbox import _workflow_input  # pyright: ignore[reportPrivateUsage]
from app.workflows.visual_ocr import VisualOcrWorkflowInput
from retry_pipeline_fixture import SyntheticDownloader, SyntheticStorage
from test_analysis_retry_integration import failed_current, retry
from test_creator_workspace_integration import mock_mode as mock_mode
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    audio_input,
    ocr_input,
    video_input,
)
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def acquirer(
    db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> tuple[AcquireContentMediaAsset, SyntheticDownloader]:
    monkeypatch.setattr(
        "app.infrastructure.persistence.content_media_asset_uow.SessionLocal", db.sessions
    )
    release = asyncio.Event()
    release.set()
    downloader = SyntheticDownloader(asyncio.Event(), release)
    return AcquireContentMediaAsset(
        SqlAlchemyContentMediaAssetUnitOfWork(), downloader, SyntheticStorage()
    ), downloader


async def replace_source(
    db: MigrationDatabase, actor: ConnectionActor, asset: ContentMediaAsset
) -> CanonicalMediaAsset:
    async with db.sessions.begin() as session:
        replacement = await SqlAlchemyContentMediaAssetRepository(session).register(
            RegisterContentMediaAssetInput(
                actor.creator_id,
                asset.content_item_id,
                "synthetic/B",
                "video",
                "video/mp4",
                9,
                "b" * 64,
            )
        )
        assert replacement and replacement.id != asset.id
    return replacement


async def test_handoff_is_atomic_pinned_and_redelivery_safe(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_migration_db
    actor, account, asset, item = await failed_current(db)
    assert (await retry(db, actor, account, item)).outcome == "STARTED"
    assert asset.source_url
    context = AnalysisRecoveryContext(asset_id=asset.id, generation=1, source_revision=1)
    async with db.sessions() as session:
        await SqlAlchemyContentMediaAssetRepository(session).mark_stored(
            asset.id,
            storage_key="synthetic/A",
            content_type="video/mp4",
            byte_size=9,
            sha256="a" * 64,
            source_url=asset.source_url,
            source_revision=1,
            recovery=context,
        )
        await session.rollback()
    async with db.sessions() as session:
        source = await session.get(ContentMediaAsset, asset.id)
        assert source and source.acquisition_state == "referenced"
        assert not await session.scalar(
            select(OutboxEvent.id).where(
                OutboxEvent.aggregate_id == asset.id,
                OutboxEvent.event_type.in_(MEDIA_EVENT_TYPES[1:]),
            )
        )
        event = await session.scalar(
            select(OutboxEvent).where(
                OutboxEvent.aggregate_id == asset.id,
                OutboxEvent.payload["generation"].as_integer() == 1,
            )
        )
        assert event
        request = _workflow_input(MEDIA_ACQUISITION_REQUESTED, event.payload)
    service, downloader = acquirer(db, monkeypatch)
    from app.workflows.media_acquisition import MediaAcquisitionWorkflowInput

    assert isinstance(request, MediaAcquisitionWorkflowInput)
    assert request.generation == 1 and request.source_revision == 1
    activity = MediaAcquisitionActivities(service)
    assert await activity.acquire_content_media_asset(request) == asset.id
    async with db.sessions.begin() as session:
        downstream = list(
            (
                await session.scalars(
                    select(OutboxEvent).where(
                        OutboxEvent.aggregate_id == asset.id,
                        OutboxEvent.event_type.in_(MEDIA_EVENT_TYPES[1:]),
                    )
                )
            ).all()
        )
        assert {e.event_type for e in downstream} == set(MEDIA_EVENT_TYPES[1:])
        for event in downstream:
            assert event.payload["generation"] == 1
            assert event.payload["source_revision"] == 1
            assert event.payload["source_sha256"] == "a" * 64
            assert event.payload["asset_id"] == str(asset.id)
            with pytest.raises(ValueError, match="recovery source hash"):
                _workflow_input(
                    event.event_type,
                    {key: value for key, value in event.payload.items() if key != "source_sha256"},
                )
            parsed = _workflow_input(event.event_type, event.payload)
            assert isinstance(
                parsed,
                (
                    MediaMeasurementWorkflowInput,
                    AudioMeasurementWorkflowInput,
                    ContentTranscriptionWorkflowInput,
                    VisualOcrWorkflowInput,
                ),
            )
            assert parsed.generation == 1
            assert parsed.source_revision == 1
            assert parsed.source_sha256 == "a" * 64
            assert event.deduplication_key.endswith(":retry1")
        await session.execute(
            update(OutboxEvent)
            .where(
                OutboxEvent.aggregate_id == asset.id,
                OutboxEvent.event_type.in_(MEDIA_EVENT_TYPES[1:]),
            )
            .values(dispatched_at=func.clock_timestamp())
        )
    # Reconstruct from the committed acquisition intent after a process/ACK loss.
    assert (
        await MediaAcquisitionActivities(service).acquire_content_media_asset(request) == asset.id
    )
    assert downloader.calls == 1
    async with db.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(
                    OutboxEvent.aggregate_id == asset.id,
                    OutboxEvent.event_type.in_(MEDIA_EVENT_TYPES[1:]),
                )
            )
            == 4
        )


@pytest.mark.parametrize("recovery", [False, True])
async def test_historical_acquisition_only_recovery_is_current_fenced(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
    recovery: bool,
) -> None:
    db = isolated_migration_db
    actor, _, asset, _ = await failed_current(db)
    await replace_source(db, actor, asset)
    service, _ = acquirer(db, monkeypatch)
    request = AcquireContentMediaAssetInput(
        actor.creator_id,
        asset.id,
        1,
        AnalysisRecoveryContext(asset_id=asset.id, generation=1, source_revision=1)
        if recovery
        else None,
    )
    if recovery:
        with pytest.raises(StaleMediaReferenceError):
            await service.execute(request)
    else:
        acquired = await service.execute(request)
        assert acquired.acquisition_state == "stored"
        async with db.sessions() as session:
            events = list(
                (
                    await session.scalars(
                        select(OutboxEvent).where(
                            OutboxEvent.aggregate_id == asset.id,
                            OutboxEvent.event_type.in_(MEDIA_EVENT_TYPES[1:]),
                        )
                    )
                ).all()
            )
            assert len(events) == 4
            assert all("generation" not in event.payload for event in events)


@pytest.mark.parametrize("producer", ["video", "audio", "ocr", "stt"])
async def test_all_recovery_producer_writes_reject_superseded_source(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
    producer: str,
) -> None:
    db = isolated_migration_db
    actor, _, asset, _ = await failed_current(db)
    service, _ = acquirer(db, monkeypatch)
    await service.execute(
        AcquireContentMediaAssetInput(
            actor.creator_id,
            asset.id,
            1,
            AnalysisRecoveryContext(asset_id=asset.id, generation=1, source_revision=1),
        )
    )
    await replace_source(db, actor, asset)
    with pytest.raises(MediaAnalysisSourceChangedError):
        async with db.sessions.begin() as session:
            repository = SqlAlchemyMediaAnalysisRepository(session)
            if producer == "video":
                await repository.persist_video(
                    replace(video_input(asset.id, version=3), source_revision=1)
                )
            elif producer == "audio":
                await repository.persist_audio(replace(audio_input(asset.id), source_revision=1))
            elif producer == "ocr":
                await repository.persist_ocr(
                    replace(ocr_input(asset.id, asset.content_item_id), source_revision=1)
                )
            else:
                await SqlAlchemyContentTranscriptRepository(session).register_generated(
                    GeneratedTranscriptInput(
                        asset_id=asset.id,
                        source_revision=1,
                        media_source_sha256="a" * 64,
                        stt_version=1,
                        model_id="whisper.cpp-tiny.en",
                        config_version="v1-sns-cpu",
                        language=None,
                        text="",
                        segments=(),
                    ),
                    sha256(b"").hexdigest(),
                )
    async with db.sessions() as session:
        for model in (
            ContentVideoAnalysis,
            ContentAudioAnalysis,
            ContentVisualOcrAnalysis,
            ContentTranscript,
        ):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_historical_manual_and_generated_transcripts_still_write(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_migration_db
    actor, _, asset, _ = await failed_current(db)
    service, _ = acquirer(db, monkeypatch)
    await service.execute(AcquireContentMediaAssetInput(actor.creator_id, asset.id, 1))
    await replace_source(db, actor, asset)
    async with db.sessions.begin() as session:
        repository = SqlAlchemyContentTranscriptRepository(session)
        manual = await repository.register(
            RegisterContentTranscriptInput(
                actor.creator_id,
                asset.content_item_id,
                asset.id,
                "en",
                "Historical manual",
                "c" * 64,
            )
        )
        generated = await repository.register_generated(
            GeneratedTranscriptInput(
                asset_id=asset.id,
                stt_version=1,
                model_id="whisper.cpp-tiny.en",
                config_version="v1-sns-cpu",
                language=None,
                text="",
                segments=(),
            ),
            sha256(b"").hexdigest(),
        )
        assert manual and generated
        assert manual.media_asset_id == generated.transcript.media_asset_id == asset.id
