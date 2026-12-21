import asyncio
from datetime import UTC, datetime
from hashlib import sha256
from os import environ
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select
from temporalio.client import Client
from temporalio.worker import Worker

from app.config import get_settings
from app.content.media_measurements import MaterializedStoredObject
from app.content.models import (
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
    ContentTranscript,
    ContentTranscriptSegment,
)
from app.content.speech_transcription import SpeechTranscriptResult, TranscribeStoredMedia
from app.content.transcripts import RegisterGeneratedTranscript
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal
from app.infrastructure.object_storage import S3ObjectStorage
from app.infrastructure.persistence.content_transcript_uow import (
    SqlAlchemyContentTranscriptUnitOfWork,
)
from app.infrastructure.persistence.content_transcripts import (
    SqlAlchemyContentTranscriptReadRepository,
)
from app.infrastructure.persistence.media_measurement_assets import (
    SqlAlchemyMediaMeasurementAssetInspector,
)
from app.infrastructure.temporal import (
    ContentTranscriptionLaunchStatus,
    TemporalContentTranscriptionLauncher,
)
from app.infrastructure.whisper_cpp import (
    FfmpegAudioExtractor,
    StoredMediaAudioInspector,
    WhisperCppTranscriber,
)
from app.social.models import SocialAccount, SocialPlatform
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.content_transcription import (
    ContentTranscriptionWorkflow,
    ContentTranscriptionWorkflowInput,
    ContentTranscriptionWorkflowResult,
)
from app.workflows.content_transcription_activities import ContentTranscriptionActivities


async def _run(*command: str) -> None:
    process = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    assert await process.wait() == 0


class CountingTranscriber:
    def __init__(self, real: WhisperCppTranscriber) -> None:
        self.real = real
        self.calls = 0

    async def transcribe(self, audio_path: Path, output_prefix: Path) -> SpeechTranscriptResult:
        self.calls += 1
        return await self.real.transcribe(audio_path, output_prefix)


class RecordingMaterializer:
    def __init__(self, storage: S3ObjectStorage) -> None:
        self.storage = storage
        self.directories: list[Path] = []

    async def download_to_file(
        self, storage_key: str, destination: Path, *, max_bytes: int
    ) -> MaterializedStoredObject:
        self.directories.append(destination.parent)
        return await self.storage.download_to_file(storage_key, destination, max_bytes=max_bytes)


@pytest.mark.integration
@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_real_speech_silence_no_audio_and_idempotency(tmp_path: Path) -> None:
    if environ.get("RUN_STT_INTEGRATION") != "1":
        pytest.skip("set RUN_STT_INTEGRATION=1 with real PostgreSQL, MinIO, Temporal and STT model")
    settings = get_settings()
    if settings.stt_model_path is None:
        pytest.skip("APP_STT_MODEL_PATH is required")
    speech_aiff = tmp_path / "speech.aiff"
    speech = tmp_path / "speech.mp4"
    silence = tmp_path / "silence.mp4"
    no_audio = tmp_path / "no-audio.mp4"
    await _run(
        "say", "-v", "Fred", "-o", str(speech_aiff), "The quick brown fox jumps over the lazy dog."
    )
    await _run(
        "ffmpeg",
        "-y",
        "-i",
        str(speech_aiff),
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=160x120:r=25",
        "-shortest",
        "-c:v",
        "mpeg4",
        "-c:a",
        "aac",
        str(speech),
    )
    await _run(
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=160x120:r=25",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=16000:cl=mono",
        "-t",
        "3",
        "-c:v",
        "mpeg4",
        "-c:a",
        "aac",
        str(silence),
    )
    await _run(
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=160x120:r=25",
        "-t",
        "3",
        "-c:v",
        "mpeg4",
        str(no_audio),
    )
    storage = S3ObjectStorage(
        endpoint_url=settings.s3_endpoint_url,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key,
        bucket=settings.s3_bucket,
    )
    creator_id, account_id, content_id = uuid4(), uuid4(), uuid4()
    assets: dict[str, UUID] = {}
    keys: list[str] = []
    for label, path in (("speech", speech), ("silence", silence), ("no_audio", no_audio)):
        asset_id = uuid4()
        assets[label] = asset_id
        key = f"stage-six-b/{asset_id}"
        keys.append(key)
        await storage.put_object(key, path, "video/mp4")
    try:
        async with SessionLocal() as session:
            now = datetime.now(UTC)
            session.add(Creator(id=creator_id, display_name="stage six b"))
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
            for (label, path), key in zip(
                (("speech", speech), ("silence", silence), ("no_audio", no_audio)),
                keys,
                strict=True,
            ):
                payload = path.read_bytes()
                session.add(
                    ContentMediaAsset(
                        id=assets[label],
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
        counter = CountingTranscriber(
            WhisperCppTranscriber(
                settings.stt_executable,
                settings.stt_model_path,
                settings.stt_inference_timeout_seconds,
            )
        )
        materializer = RecordingMaterializer(storage)
        service = TranscribeStoredMedia(
            SqlAlchemyMediaMeasurementAssetInspector(),
            SqlAlchemyContentTranscriptReadRepository(),
            materializer,
            StoredMediaAudioInspector(),
            FfmpegAudioExtractor(),
            counter,
            RegisterGeneratedTranscript(SqlAlchemyContentTranscriptUnitOfWork()),
            max_bytes=settings.media_download_max_bytes,
        )
        activities = ContentTranscriptionActivities(service)
        client = await Client.connect(
            settings.temporal_target, namespace=settings.temporal_namespace
        )
        queue = f"content-transcription-test-{uuid4()}"
        async with Worker(
            client,
            task_queue=queue,
            workflows=[ContentTranscriptionWorkflow],
            activities=[
                AnalysisStatusActivities().record_analysis_execution,
                activities.transcribe_stored_content,
            ],
            max_concurrent_activities=1,
        ):
            results: dict[str, ContentTranscriptionWorkflowResult] = {}
            for label in ("speech", "silence", "no_audio"):
                data = ContentTranscriptionWorkflowInput(asset_id=assets[label])
                results[label] = await client.execute_workflow(
                    ContentTranscriptionWorkflow.__name__,
                    data,
                    id=f"content-transcription-test:{assets[label]}",
                    task_queue=queue,
                    result_type=ContentTranscriptionWorkflowResult,
                )
            rerun = await client.execute_workflow(
                ContentTranscriptionWorkflow.__name__,
                ContentTranscriptionWorkflowInput(asset_id=assets["speech"]),
                id=f"content-transcription-rerun:{assets['speech']}",
                task_queue=queue,
                result_type=ContentTranscriptionWorkflowResult,
            )
            launcher = TemporalContentTranscriptionLauncher(client, task_queue=queue)
            launch_data = ContentTranscriptionWorkflowInput(asset_id=assets["speech"])
            launch_first = await launcher.start(launch_data)
            assert launch_first.status == ContentTranscriptionLaunchStatus.STARTED
            launched = await client.get_workflow_handle(launch_first.workflow_id).result()
            assert isinstance(launched, dict)
            assert launched["status"] == "already_completed"
            launch_second = await launcher.start(launch_data)
            assert launch_second.status == ContentTranscriptionLaunchStatus.ALREADY_COMPLETED
        assert results["speech"].status == "transcribed"
        assert rerun.status == "already_completed"
        assert rerun.transcript_id == results["speech"].transcript_id
        assert results["silence"].status == "transcribed"
        assert results["silence"].segment_count == 0
        assert results["silence"].language is None
        assert results["no_audio"].status == "no_audio"
        assert results["no_audio"].transcript_id is None
        assert counter.calls == 2
        assert len(materializer.directories) == 3
        assert all(not directory.exists() for directory in materializer.directories)
        async with SessionLocal() as session:
            speech_row = await session.scalar(
                select(ContentTranscript).where(
                    ContentTranscript.id == results["speech"].transcript_id
                )
            )
            assert speech_row is not None
            words = speech_row.text.lower().split()
            assert all(word in words for word in ("quick", "fox", "jumps", "lazy"))
            assert "dog" in speech_row.text.lower()
            assert speech_row.language == "en"
            assert speech_row.model_id == "whisper.cpp-tiny.en"
            segments = (
                await session.scalars(
                    select(ContentTranscriptSegment).where(
                        ContentTranscriptSegment.transcript_id == speech_row.id
                    )
                )
            ).all()
            assert segments and segments[0].start_seconds >= 0
            assert segments[0].end_seconds <= 5
            silence_row = await session.scalar(
                select(ContentTranscript).where(
                    ContentTranscript.id == results["silence"].transcript_id
                )
            )
            assert silence_row is not None and silence_row.text == ""
            assert (
                await session.scalar(
                    select(ContentTranscriptSegment.id).where(
                        ContentTranscriptSegment.transcript_id == silence_row.id
                    )
                )
                is None
            )
            assert (
                await session.scalar(
                    select(ContentTranscript.id).where(
                        ContentTranscript.media_asset_id == assets["no_audio"]
                    )
                )
                is None
            )
    finally:
        for key in keys:
            await storage.delete_object(key)
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
