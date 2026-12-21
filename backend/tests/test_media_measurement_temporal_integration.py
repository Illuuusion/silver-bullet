import asyncio
import tempfile
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from os import environ
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete
from temporalio import activity
from temporalio.client import Client, WorkflowFailureError
from temporalio.worker import Worker

from app.config import get_settings
from app.content.media_measurements import (
    MeasureStoredVideoTechnicalMetadata,
    StoredMediaAssetMetadata,
    VideoCutDetectorPort,
    VideoMeasurementCorruptMediaError,
    VideoMeasurementIntegrityError,
    VideoProbePort,
    VideoTechnicalMeasurementV1,
)
from app.content.models import (
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
)
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.object_storage import S3ObjectStorage
from app.infrastructure.persistence.media_analysis_artifacts import (
    SqlAlchemyMediaAnalysisReadRepository,
)
from app.infrastructure.video_probe import FfmpegVideoCutDetector, FfprobeVideoProbe
from app.social.models import SocialAccount, SocialPlatform
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.audio_measurement import (
    AudioMeasurementWorkflow,
    AudioMeasurementWorkflowInput,
    AudioMeasurementWorkflowResult,
)
from app.workflows.audio_measurement_activities import MeasureStoredAudioActivities
from app.workflows.content_page_sync import CONTENT_INGESTION_TASK_QUEUE
from app.workflows.media_measurement import (
    MEASURE_STORED_VIDEO_TECHNICAL_ACTIVITY,
    MediaMeasurementWorkflow,
    MediaMeasurementWorkflowInput,
    MediaMeasurementWorkflowResult,
)
from app.workflows.media_measurement_activities import MeasureStoredVideoTechnicalActivities


def _require_stage_five_services() -> None:
    if environ.get("RUN_VIDEO_MEASUREMENT_INTEGRATION") != "1":
        pytest.skip(
            "set RUN_VIDEO_MEASUREMENT_INTEGRATION=1 for PostgreSQL, MinIO, Temporal, ffmpeg"
        )


@pytest.mark.integration
@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_real_temporal_minio_postgres_and_ffprobe_measure_stored_video(
    tmp_path: Path,
) -> None:
    _require_stage_five_services()
    video = tmp_path / "fixture.mp4"
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=320x240:r=25",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:cl=mono",
        "-t",
        "1",
        "-shortest",
        "-c:v",
        "mpeg4",
        "-c:a",
        "aac",
        str(video),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert await process.wait() == 0
    settings = get_settings()
    storage = S3ObjectStorage(
        endpoint_url=settings.s3_endpoint_url,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key,
        bucket=settings.s3_bucket,
    )
    creator_id, account_id, content_id, asset_id = uuid4(), uuid4(), uuid4(), uuid4()
    key = f"stage-five/{asset_id}"
    payload = video.read_bytes()
    await storage.put_object(key, video, "video/mp4")
    try:
        async with SessionLocal() as session:
            now = datetime.now(UTC)
            session.add(Creator(id=creator_id, display_name="stage five"))
            await session.flush()
            session.add(
                SocialAccount(
                    id=account_id,
                    creator_id=creator_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=str(account_id),
                    raw_payload={},
                    fetched_at=now,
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
                    fetched_at=now,
                )
            )
            await session.flush()
            session.add(
                ContentMediaAsset(
                    id=asset_id,
                    content_item_id=content_id,
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key=key,
                    media_kind=ContentMediaKind.VIDEO,
                    content_type="video/mp4",
                    byte_size=len(payload),
                    sha256=sha256(payload).hexdigest(),
                )
            )
            await session.commit()
        before_measurement = await _asset_snapshot(asset_id)
        client = await Client.connect(
            settings.temporal_target, namespace=settings.temporal_namespace
        )
        queue = f"{CONTENT_INGESTION_TASK_QUEUE}-stage-five-{uuid4()}"
        activities = MeasureStoredVideoTechnicalActivities()
        audio_activities = MeasureStoredAudioActivities()
        async with Worker(
            client,
            task_queue=queue,
            workflows=[MediaMeasurementWorkflow, AudioMeasurementWorkflow],
            activities=[
                AnalysisStatusActivities().record_analysis_execution,
                activities.measure_stored_video_technical,
                audio_activities.measure_stored_audio_technical,
            ],
        ):
            result = await client.execute_workflow(
                MediaMeasurementWorkflow.__name__,
                MediaMeasurementWorkflowInput(content_media_asset_id=asset_id),
                id=f"stage-five-{uuid4()}",
                task_queue=queue,
                result_type=MediaMeasurementWorkflowResult,
            )
            audio_result = await client.execute_workflow(
                AudioMeasurementWorkflow.__name__,
                AudioMeasurementWorkflowInput(content_media_asset_id=asset_id),
                id=f"stage-seven-{uuid4()}",
                task_queue=queue,
                result_type=AudioMeasurementWorkflowResult,
            )
        assert audio_result.audio_measurement.silence_fraction == "1"
        assert audio_result.audio_measurement.active_audio_fraction == "0"
        assert audio_result.audio_measurement.audio_duration_seconds is not None
        assert (
            Decimal("1")
            <= Decimal(audio_result.audio_measurement.audio_duration_seconds)
            < Decimal("1.1")
        )
        measured = result.technical_measurement
        assert result.asset_id == asset_id
        assert (measured.width, measured.height, measured.frame_rate) == (320, 240, "25/1")
        assert measured.has_video_stream and measured.has_audio_stream
        assert measured.duration_seconds is not None
        assert result.cut_measurement.cut_count == 0
        assert result.cut_measurement.cuts_per_minute == "0"
        analyses = SqlAlchemyMediaAnalysisReadRepository()
        video_artifact = await analyses.video(
            asset_id, sha256(payload).hexdigest(), 1, result.measurement_version, "scene-0.30"
        )
        audio_artifact = await analyses.audio(
            asset_id,
            sha256(payload).hexdigest(),
            1,
            audio_result.measurement_version,
            "first-audio-samples-silence-50db-0.25s",
        )
        assert video_artifact is not None and video_artifact.cut_timestamps_seconds == ()
        assert audio_artifact is not None and audio_artifact.status == "observed"
        assert await _asset_snapshot(asset_id) == before_measurement
    finally:
        await storage.delete_object(key)
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()


class _StaticInspector:
    def __init__(self, asset: StoredMediaAssetMetadata) -> None:
        self._asset = asset

    async def inspect(self, asset_id: object) -> StoredMediaAssetMetadata:
        _ = asset_id
        return self._asset


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_minio_and_ffprobe_measure_video_without_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_stage_five_services()
    video = tmp_path / "no-audio.mp4"
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=320x240:r=25",
        "-t",
        "1",
        "-c:v",
        "mpeg4",
        str(video),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert await process.wait() == 0
    storage, key = _storage_and_key()
    payload = video.read_bytes()
    await storage.put_object(key, video, "video/mp4")
    materialized = _use_test_temp_root(monkeypatch, tmp_path)
    try:
        measurement = await _service_for(key, payload).execute(uuid4())
        observed = measurement[1]
        assert (observed.width, observed.height, observed.frame_rate) == (320, 240, "25/1")
        assert observed.duration_seconds is not None
        assert observed.has_video_stream and not observed.has_audio_stream
        assert not list(materialized.iterdir())
    finally:
        await storage.delete_object(key)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_minio_corrupt_video_is_rejected_by_ffprobe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_stage_five_services()
    corrupt = tmp_path / "not-a-video.mp4"
    corrupt.write_bytes(b"stage-five-definitely-not-media")
    storage, key = _storage_and_key()
    payload = corrupt.read_bytes()
    await storage.put_object(key, corrupt, "video/mp4")
    materialized = _use_test_temp_root(monkeypatch, tmp_path)
    try:
        with pytest.raises(VideoMeasurementCorruptMediaError):
            await _service_for(key, payload).execute(uuid4())
        assert not list(materialized.iterdir())
    finally:
        await storage.delete_object(key)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_minio_integrity_mismatch_skips_ffprobe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_stage_five_services()
    stored = tmp_path / "object.mp4"
    stored.write_bytes(b"actual object bytes")
    storage, key = _storage_and_key()
    await storage.put_object(key, stored, "video/mp4")
    materialized = _use_test_temp_root(monkeypatch, tmp_path)

    class _ProbeThatMustNotRun:
        async def inspect(self, local_path: Path, *, asset_id: UUID) -> VideoTechnicalMeasurementV1:
            _ = local_path, asset_id
            raise AssertionError("ffprobe must not run after an integrity mismatch")

    try:
        service = _service_for(key, b"claimed bytes", probe=_ProbeThatMustNotRun())
        with pytest.raises(VideoMeasurementIntegrityError):
            await service.execute(uuid4())
        assert not list(materialized.iterdir())
    finally:
        await storage.delete_object(key)


@pytest.mark.integration
@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_real_temporal_corrupt_video_is_attempted_once(tmp_path: Path) -> None:
    _require_stage_five_services()
    corrupt = tmp_path / "corrupt.mp4"
    corrupt.write_bytes(b"stage-five-temporal-corrupt-media")
    storage, key = _storage_and_key()
    payload = corrupt.read_bytes()
    await storage.put_object(key, corrupt, "video/mp4")
    creator_id, account_id, content_id, asset_id = uuid4(), uuid4(), uuid4(), uuid4()
    try:
        await engine.dispose()
        async with SessionLocal() as session:
            now = datetime.now(UTC)
            session.add(Creator(id=creator_id, display_name="stage five corrupt"))
            await session.flush()
            session.add(
                SocialAccount(
                    id=account_id,
                    creator_id=creator_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=str(account_id),
                    raw_payload={},
                    fetched_at=now,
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
                    fetched_at=now,
                )
            )
            await session.flush()
            session.add(
                ContentMediaAsset(
                    id=asset_id,
                    content_item_id=content_id,
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key=key,
                    media_kind=ContentMediaKind.VIDEO,
                    content_type="video/mp4",
                    byte_size=len(payload),
                    sha256=sha256(payload).hexdigest(),
                )
            )
            await session.commit()

        class CountingActivities:
            def __init__(self) -> None:
                self.calls = 0
                self._delegate = MeasureStoredVideoTechnicalActivities()

            @activity.defn(name=MEASURE_STORED_VIDEO_TECHNICAL_ACTIVITY)
            async def measure(
                self, data: MediaMeasurementWorkflowInput
            ) -> MediaMeasurementWorkflowResult:
                self.calls += 1
                return await self._delegate.measure_stored_video_technical(data)

        settings = get_settings()
        client = await Client.connect(
            settings.temporal_target, namespace=settings.temporal_namespace
        )
        queue = f"{CONTENT_INGESTION_TASK_QUEUE}-stage-five-corrupt-{uuid4()}"
        activities = CountingActivities()
        async with Worker(
            client,
            task_queue=queue,
            workflows=[MediaMeasurementWorkflow],
            activities=[AnalysisStatusActivities().record_analysis_execution, activities.measure],
        ):
            with pytest.raises(WorkflowFailureError) as caught:
                await client.execute_workflow(
                    MediaMeasurementWorkflow.__name__,
                    MediaMeasurementWorkflowInput(content_media_asset_id=asset_id),
                    id=f"stage-five-corrupt-{uuid4()}",
                    task_queue=queue,
                )
        error: BaseException | None = caught.value
        error_types: list[str] = []
        while error is not None:
            error_types.append(type(error).__name__)
            error = error.__cause__
        assert "ApplicationError" in error_types
        assert activities.calls == 1
    finally:
        await storage.delete_object(key)
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


def _storage_and_key() -> tuple[S3ObjectStorage, str]:
    settings = get_settings()
    return (
        S3ObjectStorage(
            endpoint_url=settings.s3_endpoint_url,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key,
            bucket=settings.s3_bucket,
        ),
        f"stage-five/{uuid4()}",
    )


async def _asset_snapshot(asset_id: UUID) -> tuple[object, ...]:
    async with SessionLocal() as session:
        asset = await session.get(ContentMediaAsset, asset_id)
    assert asset is not None
    return (
        asset.id,
        asset.content_item_id,
        asset.source_url,
        asset.acquisition_state,
        asset.storage_key,
        asset.media_kind,
        asset.content_type,
        asset.byte_size,
        asset.sha256,
        asset.width,
        asset.height,
        asset.duration_seconds,
        asset.created_at,
        asset.updated_at,
    )


def _use_test_temp_root(monkeypatch: pytest.MonkeyPatch, root: Path) -> Path:
    materialized = root / "materialized"
    materialized.mkdir()
    original = tempfile.TemporaryDirectory

    def temporary_directory(*, prefix: str) -> tempfile.TemporaryDirectory[str]:
        return original(dir=materialized, prefix=prefix)

    monkeypatch.setattr(
        "app.content.media_measurements.tempfile.TemporaryDirectory",
        temporary_directory,
    )
    return materialized


def _service_for(
    storage_key: str,
    payload: bytes,
    *,
    probe: VideoProbePort | None = None,
    cut_detector: VideoCutDetectorPort | None = None,
) -> MeasureStoredVideoTechnicalMetadata:
    asset_id = uuid4()
    asset = StoredMediaAssetMetadata(
        asset_id=asset_id,
        content_item_id=uuid4(),
        acquisition_state="stored",
        media_kind="video",
        storage_key=storage_key,
        content_type="video/mp4",
        byte_size=len(payload),
        sha256=sha256(payload).hexdigest(),
        duration_seconds=None,
    )
    actual_probe = probe if probe is not None else FfprobeVideoProbe()
    return MeasureStoredVideoTechnicalMetadata(
        _StaticInspector(asset),
        _storage_and_key()[0],
        actual_probe,
        cut_detector or FfmpegVideoCutDetector(),
        max_bytes=1024 * 1024,
    )
