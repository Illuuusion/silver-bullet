"""One canonical provider reference through real Level-1 services and durable artifacts."""

import asyncio
import subprocess
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from os import environ
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.worker import Worker

import app.identity.models  # noqa: F401  # pyright: ignore[reportUnusedImport]
from app.config import get_settings
from app.content.datasets import asset_split, materialize_row, row_fingerprint
from app.content.media_acquisition import AcquireContentMediaAsset
from app.content.models import (
    ContentAudioAnalysis,
    ContentFeatureBaseline,
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentTranscript,
    ContentTranscriptSegment,
    ContentVideoAnalysis,
    ContentVideoCut,
    ContentVisualObservation,
    ContentVisualOcrAnalysis,
    ContentVisualOcrFrame,
)
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.object_storage import S3ObjectStorage
from app.infrastructure.persistence.content_datasets import (
    BuildContentDataset,
    ExportContentDataset,
)
from app.infrastructure.persistence.content_media_asset_uow import (
    SqlAlchemyContentMediaAssetUnitOfWork,
)
from app.infrastructure.persistence.content_representations import (
    BuildContentRepresentation,
    SqlAlchemyContentRepresentationReadRepository,
)
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.persistence.social_content import SqlAlchemyContentMediaReferenceRepository
from app.infrastructure.temporal import (
    ContentTranscriptionLaunchStatus,
    TemporalAudioMeasurementLauncher,
    TemporalContentPageSyncLauncher,
    TemporalContentTranscriptionLauncher,
    TemporalMediaAcquisitionLauncher,
    TemporalMediaMeasurementLauncher,
    TemporalVisualOcrLauncher,
)
from app.social.models import SocialAccount, SocialPlatform
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.audio_measurement import AudioMeasurementWorkflow
from app.workflows.audio_measurement_activities import MeasureStoredAudioActivities
from app.workflows.content_transcription import ContentTranscriptionWorkflow
from app.workflows.content_transcription_activities import ContentTranscriptionActivities
from app.workflows.media_acquisition import MediaAcquisitionWorkflow, MediaAcquisitionWorkflowInput
from app.workflows.media_acquisition_activities import MediaAcquisitionActivities
from app.workflows.media_measurement import MediaMeasurementWorkflow
from app.workflows.media_measurement_activities import MeasureStoredVideoTechnicalActivities
from app.workflows.media_outbox import (
    MEDIA_ACQUISITION_REQUESTED,
    MEDIA_AUDIO_MEASUREMENT_REQUESTED,
    MEDIA_EVENT_TYPES,
    MEDIA_OCR_REQUESTED,
    MEDIA_TRANSCRIPTION_REQUESTED,
    MEDIA_VIDEO_MEASUREMENT_REQUESTED,
)
from app.workflows.outbox import (
    ContentPageSyncOutboxDispatcher,
    MediaLauncher,
    _workflow_input,  # pyright: ignore[reportPrivateUsage]
)
from app.workflows.visual_ocr import VisualOcrWorkflow
from app.workflows.visual_ocr_activities import VisualOcrActivities
from test_media_acquisition_integration import ControlledDownloader
from test_visual_ocr import make_fixture_video


def _golden_video(tmp_path: Path) -> Path:
    silent = tmp_path / "silent.mp4"
    speech = tmp_path / "speech.aiff"
    golden = tmp_path / "golden.mp4"
    make_fixture_video(silent, (("HELLO WORLD", "2"), ("TEST", "2")))
    subprocess.run(
        ["say", "-v", "Fred", "-o", str(speech), "The quick brown fox jumps over the lazy dog."],
        check=True,
        timeout=30,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-i",
            str(silent),
            "-i",
            str(speech),
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-af",
            "apad",
            "-t",
            "4",
            str(golden),
        ],
        check=True,
        timeout=30,
    )
    return golden


async def _events(asset_id: UUID) -> list[OutboxEvent]:
    async with SessionLocal() as session:
        return list(
            (
                await session.scalars(
                    select(OutboxEvent)
                    # Preserve the exact Level-1 intent inventory assertions;
                    # Stage 16D assembly intents are a separate consumer.
                    .where(
                        OutboxEvent.aggregate_id == asset_id,
                        OutboxEvent.event_type.in_(MEDIA_EVENT_TYPES),
                    )
                    .order_by(OutboxEvent.created_at, OutboxEvent.id)
                )
            ).all()
        )


async def _inventory(asset_id: UUID, content_id: UUID) -> dict[str, list[tuple[Any, ...]]]:
    """Every read uses a new session, never an Activity's identity map."""
    async with SessionLocal() as session:
        video = (
            await session.scalars(
                select(ContentVideoAnalysis).where(ContentVideoAnalysis.media_asset_id == asset_id)
            )
        ).all()
        audio = (
            await session.scalars(
                select(ContentAudioAnalysis).where(ContentAudioAnalysis.media_asset_id == asset_id)
            )
        ).all()
        ocr = (
            await session.scalars(
                select(ContentVisualOcrAnalysis).where(
                    ContentVisualOcrAnalysis.media_asset_id == asset_id
                )
            )
        ).all()
        transcript = (
            await session.scalars(
                select(ContentTranscript).where(
                    ContentTranscript.media_asset_id == asset_id, ContentTranscript.origin == "stt"
                )
            )
        ).all()
        cuts = (
            await session.scalars(
                select(ContentVideoCut)
                .where(ContentVideoCut.video_analysis_id.in_([row.id for row in video]))
                .order_by(ContentVideoCut.ordinal)
            )
        ).all()
        frames = (
            await session.scalars(
                select(ContentVisualOcrFrame)
                .where(ContentVisualOcrFrame.ocr_analysis_id.in_([row.id for row in ocr]))
                .order_by(ContentVisualOcrFrame.ordinal)
            )
        ).all()
        segments = (
            await session.scalars(
                select(ContentTranscriptSegment)
                .where(ContentTranscriptSegment.transcript_id.in_([row.id for row in transcript]))
                .order_by(ContentTranscriptSegment.ordinal)
            )
        ).all()
        legacy = [
            (
                await session.scalars(
                    select(ContentFeatureBaseline.id).where(
                        ContentFeatureBaseline.content_item_id == content_id
                    )
                )
            ).all(),
            (
                await session.scalars(
                    select(ContentVisualObservation.id).where(
                        ContentVisualObservation.media_asset_id == asset_id
                    )
                )
            ).all(),
        ]
    return {
        "video": [
            (
                row.id,
                row.source_sha256,
                row.measurement_version,
                row.duration_seconds,
                row.width,
                row.height,
                row.frame_rate,
                row.has_video_stream,
                row.has_audio_stream,
                row.cut_count,
                row.status,
            )
            for row in video
        ],
        "audio": [
            (
                row.id,
                row.source_sha256,
                row.measurement_version,
                row.audio_duration_seconds,
                row.silence_fraction,
                row.active_audio_fraction,
                row.rms_dbfs,
                row.peak_dbfs,
                row.status,
            )
            for row in audio
        ],
        "ocr": [
            (
                row.id,
                row.source_sha256,
                row.frame_sampling_version,
                row.ocr_version,
                row.ocr_runtime_id,
                row.ocr_config_version,
                row.status,
            )
            for row in ocr
        ],
        "transcript": [
            (
                row.id,
                row.origin,
                row.stt_version,
                row.model_id,
                row.config_version,
                row.text,
                row.media_asset_id,
                row.language,
            )
            for row in transcript
        ],
        "cuts": [(row.id, row.ordinal, row.timestamp_seconds) for row in cuts],
        "frames": [
            (row.id, row.ordinal, row.requested_timestamp_seconds, row.recognized_text)
            for row in frames
        ],
        "segments": [
            (row.id, row.ordinal, row.start_seconds, row.end_seconds, row.text) for row in segments
        ],
        "legacy": [(tuple(group)) for group in legacy],
    }


@pytest.mark.integration
@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_golden_level_one_from_reference_through_rerun(tmp_path: Path) -> None:
    if environ.get("RUN_GOLDEN_LEVEL_ONE_INTEGRATION") != "1":
        pytest.skip("set RUN_GOLDEN_LEVEL_ONE_INTEGRATION=1 for the real service gate")
    real_stt = bool(environ.get("APP_STT_MODEL_PATH"))
    settings = get_settings()
    fixture = _golden_video(tmp_path)
    payload = fixture.read_bytes()
    source_sha = sha256(payload).hexdigest()
    storage = S3ObjectStorage(
        endpoint_url=settings.s3_endpoint_url,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key,
        bucket=settings.s3_bucket,
    )
    creator_id, account_id, content_id = uuid4(), uuid4(), uuid4()
    asset_id: UUID | None = None
    storage_key: str | None = None
    try:
        async with SessionLocal() as session:
            session.add(Creator(id=creator_id, display_name="golden level one"))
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
            session.add(
                ContentItem(
                    id=content_id,
                    social_account_id=account_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=str(content_id),
                    kind=ContentKind.SHORT_VIDEO,
                    raw_payload={},
                    fetched_at=datetime.now(UTC),
                )
            )
            await session.flush()
            await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
                content_id, "video", "https://provider.example/source.mp4"
            )
            asset_id = await session.scalar(
                select(ContentMediaAsset.id).where(ContentMediaAsset.content_item_id == content_id)
            )
            await session.commit()
        assert asset_id is not None
        first_events = await _events(asset_id)
        assert len(first_events) == 1
        acquisition = first_events[0]
        assert acquisition.event_type == MEDIA_ACQUISITION_REQUESTED
        assert acquisition.deduplication_key == f"media-acquisition:{asset_id}:r1"

        client = await Client.connect(
            settings.temporal_target, namespace=settings.temporal_namespace
        )
        acquisition_queue = f"golden-acquisition-{uuid4()}"
        analysis_queue = f"golden-analysis-{uuid4()}"
        stt_queue = f"golden-transcription-{uuid4()}"
        ocr_queue = f"golden-vision-{uuid4()}"
        downloader = ControlledDownloader(candidate=payload, temporary_directory=tmp_path)
        acquisition_activity = MediaAcquisitionActivities(
            AcquireContentMediaAsset(SqlAlchemyContentMediaAssetUnitOfWork(), downloader, storage)
        )
        launchers: dict[str, MediaLauncher] = {
            MEDIA_VIDEO_MEASUREMENT_REQUESTED: TemporalMediaMeasurementLauncher(
                client, analysis_queue
            ),
            MEDIA_AUDIO_MEASUREMENT_REQUESTED: TemporalAudioMeasurementLauncher(
                client, analysis_queue
            ),
            MEDIA_OCR_REQUESTED: TemporalVisualOcrLauncher(client, ocr_queue),
        }
        if real_stt:
            launchers[MEDIA_TRANSCRIPTION_REQUESTED] = TemporalContentTranscriptionLauncher(
                client, stt_queue
            )
        async with AsyncExitStack() as workers:
            await workers.enter_async_context(
                Worker(
                    client,
                    task_queue=acquisition_queue,
                    workflows=[MediaAcquisitionWorkflow],
                    activities=[
                        acquisition_activity.acquire_content_media_asset,
                        AnalysisStatusActivities().record_analysis_execution,
                    ],
                )
            )
            await workers.enter_async_context(
                Worker(
                    client,
                    task_queue=analysis_queue,
                    workflows=[MediaMeasurementWorkflow, AudioMeasurementWorkflow],
                    activities=[
                        AnalysisStatusActivities().record_analysis_execution,
                        MeasureStoredVideoTechnicalActivities().measure_stored_video_technical,
                        MeasureStoredAudioActivities().measure_stored_audio_technical,
                    ],
                )
            )
            await workers.enter_async_context(
                Worker(
                    client,
                    task_queue=ocr_queue,
                    workflows=[VisualOcrWorkflow],
                    activities=[
                        VisualOcrActivities().observe_stored_video_text,
                        AnalysisStatusActivities().record_analysis_execution,
                    ],
                    max_concurrent_activities=1,
                )
            )
            if real_stt:
                await workers.enter_async_context(
                    Worker(
                        client,
                        task_queue=stt_queue,
                        workflows=[ContentTranscriptionWorkflow],
                        activities=[
                            ContentTranscriptionActivities().transcribe_stored_content,
                            AnalysisStatusActivities().record_analysis_execution,
                        ],
                        max_concurrent_activities=1,
                    )
                )
            dispatcher = ContentPageSyncOutboxDispatcher(
                TemporalContentPageSyncLauncher(client),
                media_launchers={
                    MEDIA_ACQUISITION_REQUESTED: TemporalMediaAcquisitionLauncher(
                        client, acquisition_queue
                    ),
                    **launchers,
                },
                aggregate_id=asset_id,
            )
            assert await dispatcher.dispatch_once(), "reference/acquisition dispatch"
            assert await asyncio.wait_for(
                client.get_workflow_handle(acquisition.deduplication_key).result(), timeout=120
            ) == str(asset_id)
            async with SessionLocal() as session:
                asset = await session.get(ContentMediaAsset, asset_id)
                assert asset is not None
                assert asset.acquisition_state == ContentMediaAcquisitionState.STORED
                assert asset.source_revision == 1
                assert asset.byte_size == len(payload)
                assert asset.sha256 == source_sha
                assert asset.storage_key is not None
                storage_key = asset.storage_key
            assert downloader.calls == 1
            repeated_acquisition = await TemporalMediaAcquisitionLauncher(
                client, acquisition_queue
            ).start(MediaAcquisitionWorkflowInput(asset_id=asset_id, source_revision=1))
            assert repeated_acquisition.workflow_id == acquisition.deduplication_key
            assert repeated_acquisition.status == ContentTranscriptionLaunchStatus.ALREADY_COMPLETED
            intents = await _events(asset_id)
            assert len(intents) == 5
            by_type = {row.event_type: row for row in intents}
            assert set(by_type) == {
                MEDIA_ACQUISITION_REQUESTED,
                *(
                    MEDIA_VIDEO_MEASUREMENT_REQUESTED,
                    MEDIA_TRANSCRIPTION_REQUESTED,
                    MEDIA_AUDIO_MEASUREMENT_REQUESTED,
                    MEDIA_OCR_REQUESTED,
                ),
            }
            assert by_type[MEDIA_ACQUISITION_REQUESTED].dispatched_at is not None
            for event_type in launchers:
                assert await dispatcher.dispatch_once(), f"dispatch {event_type}"
            for event_type, launcher in launchers.items():
                event = by_type[event_type]
                await asyncio.wait_for(
                    client.get_workflow_handle(event.deduplication_key).result(),
                    timeout=900 if real_stt else 180,
                )
                assert (
                    await client.get_workflow_handle(event.deduplication_key).describe()
                ).status == WorkflowExecutionStatus.COMPLETED
                observed = await _inventory(asset_id, content_id)
                key = {
                    MEDIA_VIDEO_MEASUREMENT_REQUESTED: "video",
                    MEDIA_TRANSCRIPTION_REQUESTED: "transcript",
                    MEDIA_AUDIO_MEASUREMENT_REQUESTED: "audio",
                    MEDIA_OCR_REQUESTED: "ocr",
                }[event_type]
                assert len(observed[key]) == 1, f"durable artifact read after {event_type}"
                duplicate = cast(
                    Any, await launcher.start(_workflow_input(event_type, event.payload))
                )
                assert duplicate.workflow_id == event.deduplication_key
                assert duplicate.status == ContentTranscriptionLaunchStatus.ALREADY_COMPLETED

        first = await _inventory(asset_id, content_id)
        assert first["video"][0][1] == first["audio"][0][1] == first["ocr"][0][1] == source_sha
        assert (
            first["video"][0][2]
            == by_type[MEDIA_VIDEO_MEASUREMENT_REQUESTED].payload["measurement_version"]
        )
        assert (
            first["audio"][0][2]
            == by_type[MEDIA_AUDIO_MEASUREMENT_REQUESTED].payload["measurement_version"]
        )
        assert first["video"][0][3] is not None and first["video"][0][3] > 0
        assert first["video"][0][4:9] == (800, 240, "25/1", True, True)
        assert first["video"][0][9] == len(first["cuts"])
        assert first["video"][0][9] == 1
        assert first["video"][0][10] == "observed"
        assert [row[1] for row in first["cuts"]] == list(range(len(first["cuts"])))
        assert [row[2] for row in first["cuts"]] == sorted(row[2] for row in first["cuts"])
        assert first["audio"][0][3] is not None and first["audio"][0][3] > 0
        assert first["audio"][0][4] is not None and first["audio"][0][5] is not None
        assert abs(first["audio"][0][4] + first["audio"][0][5] - Decimal(1)) < Decimal("0.000001")
        assert first["audio"][0][8] == "observed"
        assert first["audio"][0][6] is not None and first["audio"][0][7] is not None
        assert first["ocr"][0][2:6] == tuple(
            by_type[MEDIA_OCR_REQUESTED].payload[name]
            for name in (
                "frame_sampling_version",
                "ocr_version",
                "ocr_runtime_id",
                "ocr_config_version",
            )
        )
        assert first["ocr"][0][6] == "observed"
        assert [row[1] for row in first["frames"]] == list(range(len(first["frames"])))
        assert [row[2] for row in first["frames"]] == sorted(row[2] for row in first["frames"])
        assert all(Decimal(0) <= row[2] <= Decimal(4) for row in first["frames"])
        assert all(len(row[3]) <= 2000 and len(row[3].encode()) <= 4000 for row in first["frames"])
        assert any("HELLO" in row[3] and "WORLD" in row[3] for row in first["frames"])
        assert first["legacy"] == [(), ()]
        manual_golden_id: UUID | None = None
        if not real_stt:
            # A canonical manual segment makes the same production Level-1 fixture
            # useful for Stage 9A even when the optional local STT model is absent.
            async with SessionLocal() as session:
                manual = ContentTranscript(
                    media_asset_id=asset_id,
                    origin="manual",
                    language="en",
                    text="HELLO WORLD",
                    sha256=sha256(b"HELLO WORLD").hexdigest(),
                )
                session.add(manual)
                await session.flush()
                session.add(
                    ContentTranscriptSegment(
                        transcript_id=manual.id,
                        ordinal=0,
                        start_seconds=Decimal("0.100"),
                        end_seconds=Decimal("1.000"),
                        text="HELLO WORLD",
                    )
                )
                await session.commit()
                manual_golden_id = manual.id
        representation = await BuildContentRepresentation().execute(asset_id)
        async with engine.connect() as connection:
            snapshot_transaction = await connection.begin()
            try:
                snapshot_sessions = async_sessionmaker(connection, expire_on_commit=False)
                golden_dataset = await BuildContentDataset(snapshot_sessions).execute(
                    [representation.id]
                )
                golden_export = await ExportContentDataset(snapshot_sessions).execute(
                    golden_dataset.id, tmp_path / "golden-dataset.jsonl"
                )
                assert golden_export.member_count == 1
                assert golden_dataset.fingerprint == golden_export.dataset_fingerprint
            finally:
                await snapshot_transaction.rollback()
        golden_dataset_row = materialize_row(
            representation, uuid4(), 0, asset_split(representation.media_asset_id)
        )
        assert golden_dataset_row["representation_id"] == str(representation.id)
        assert golden_dataset_row["source_sha256"] == source_sha
        assert len(row_fingerprint(golden_dataset_row)) == 64
        assert representation.representation_version == representation.schema_version == 1
        assert representation.source_sha256 == source_sha
        assert representation.duration_seconds == first["video"][0][3]
        assert representation.video_analysis_id == first["video"][0][0]
        assert representation.audio_analysis_id == first["audio"][0][0]
        assert representation.ocr_analysis_id == first["ocr"][0][0]
        assert representation.transcript_id == (
            first["transcript"][0][0] if real_stt else manual_golden_id
        )
        golden_evidence = cast(dict[str, Any], representation.evidence)
        assert golden_evidence["duration_seconds"] == format(first["video"][0][3], "f")
        assert golden_evidence["audio"]["status"] == "observed"
        assert golden_evidence["audio"]["silence_fraction"] == format(first["audio"][0][4], "f")
        timeline = golden_evidence["timeline"]
        assert timeline == sorted(
            timeline,
            key=lambda event: (
                Decimal(event["timestamp_seconds"]),
                {"cut": 0, "transcript_segment": 1, "ocr_frame": 2}[event["kind"]],
                event["ordinal"],
                event["id"],
            ),
        )
        assert timeline[0]["kind"] == "transcript_segment"
        assert next(event for event in timeline if event["kind"] == "cut")["id"] == str(
            first["cuts"][0][0]
        )
        assert next(event for event in timeline if event["kind"] == "ocr_frame")["id"] == str(
            first["frames"][0][0]
        )
        assert (
            next(event for event in timeline if event["kind"] == "ocr_frame")["recognized_text"]
            == first["frames"][0][3]
        )
        assert [event["kind"] for event in golden_evidence["timeline"]].count("cut") == 1
        assert [event["kind"] for event in golden_evidence["timeline"]].count("ocr_frame") == 1
        assert golden_evidence["ocr"]["timestamp_semantics"] == "requested_sampling_position"
        if real_stt:
            assert [event["kind"] for event in golden_evidence["timeline"]].count(
                "transcript_segment"
            ) == len(first["segments"])
        else:
            assert [event["kind"] for event in golden_evidence["timeline"]].count(
                "transcript_segment"
            ) == 1
        assert (await BuildContentRepresentation().execute(asset_id)).id == representation.id
        fresh_representation = await SqlAlchemyContentRepresentationReadRepository().get(
            representation.id
        )
        assert fresh_representation is not None
        assert fresh_representation.input_sha256 == representation.input_sha256
        assert fresh_representation.video_analysis_id == representation.video_analysis_id
        assert fresh_representation.transcript_id == representation.transcript_id
        assert fresh_representation.audio_analysis_id == representation.audio_analysis_id
        assert fresh_representation.ocr_analysis_id == representation.ocr_analysis_id
        assert fresh_representation.evidence == representation.evidence
        if real_stt:
            transcript = first["transcript"][0]
            assert transcript[6:] == (asset_id, "en")
            assert transcript[1:5] == (
                "stt",
                *[
                    by_type[MEDIA_TRANSCRIPTION_REQUESTED].payload[name]
                    for name in ("stt_version", "model_id", "config_version")
                ],
            )
            assert all(
                word in transcript[5].lower().split() for word in ("quick", "fox", "jumps", "lazy")
            )
            assert first["segments"]
            assert [row[1] for row in first["segments"]] == list(range(len(first["segments"])))
            assert all(Decimal(0) <= row[2] <= row[3] <= Decimal(4) for row in first["segments"])
            assert all(row[4].strip() for row in first["segments"])
            assert " ".join(row[4].strip() for row in first["segments"]) == transcript[5]

        async with SessionLocal() as session:
            await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
                content_id, "video", "https://provider.example/source.mp4"
            )
            await session.commit()
        async with SessionLocal() as session:
            assets = (
                await session.scalars(
                    select(ContentMediaAsset).where(ContentMediaAsset.content_item_id == content_id)
                )
            ).all()
            assert len(assets) == 1
            assert (assets[0].id, assets[0].source_revision, assets[0].sha256) == (
                asset_id,
                1,
                source_sha,
            )
        assert [(row.id, row.deduplication_key) for row in await _events(asset_id)] == [
            (row.id, row.deduplication_key) for row in intents
        ]
        assert all(
            row.dispatched_at is not None
            for row in await _events(asset_id)
            if row.event_type == MEDIA_ACQUISITION_REQUESTED or row.event_type in launchers
        )
        assert await _inventory(asset_id, content_id) == first
        print(
            "GOLDEN_LEVEL_ONE",
            {
                "asset_id": str(asset_id),
                "source_revision": 1,
                "source_sha256": source_sha,
                "byte_size": len(payload),
                "workflow_ids": {name: row.deduplication_key for name, row in by_type.items()},
                "artifact_ids": {
                    name: str(rows[0][0])
                    for name, rows in first.items()
                    if name in {"video", "audio", "ocr", "transcript"} and rows
                },
                "duration_seconds": str(first["video"][0][3]),
                "cut_count": len(first["cuts"]),
                "ocr_frame_count": len(first["frames"]),
                "segment_count": len(first["segments"]),
                "transcript_text": first["transcript"][0][5] if real_stt else None,
                "segments": first["segments"] if real_stt else [],
            },
        )
        if not real_stt:
            pytest.xfail("real Stage 6B golden inference not executed: APP_STT_MODEL_PATH unset")
    finally:
        if storage_key is not None:
            await storage.delete_object(storage_key)
        if asset_id is not None:
            async with SessionLocal() as session:
                await session.execute(
                    delete(OutboxEvent).where(OutboxEvent.aggregate_id == asset_id)
                )
                await session.execute(delete(Creator).where(Creator.id == creator_id))
                await session.commit()
        await engine.dispose()
