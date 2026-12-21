"""Real PostgreSQL, MinIO, Temporal, FFmpeg, and Tesseract Stage 8 gate."""

from datetime import UTC, datetime
from hashlib import sha256
from os import environ
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete
from temporalio.client import Client
from temporalio.worker import Worker

from app.config import get_settings
from app.content.media_analysis_artifacts import (
    PersistLevelOneMediaAnalyses,
    VisualOcrAnalysisInput,
)
from app.content.models import (
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
)
from app.content.visual_ocr import (
    FRAME_SAMPLING_VERSION,
    OCR_CONFIG_VERSION,
    OCR_RUNTIME_ID,
    OCR_VERSION,
    ObserveStoredVideoText,
    VisualOcrResultV1,
    VisualOcrTransientError,
)
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.object_storage import S3ObjectStorage
from app.infrastructure.persistence.media_analysis_artifacts import (
    SqlAlchemyMediaAnalysisReadRepository,
)
from app.infrastructure.temporal import (
    ContentTranscriptionLaunchStatus,
    TemporalVisualOcrLauncher,
)
from app.social.models import SocialAccount, SocialPlatform
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.vision_worker import build_worker
from app.workflows.visual_ocr import VisualOcrWorkflow, VisualOcrWorkflowInput
from app.workflows.visual_ocr_activities import VisualOcrActivities
from test_visual_ocr import make_fixture_video


@pytest.mark.integration
@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_real_stage_eight_temporal_ocr(tmp_path: Path) -> None:
    if environ.get("RUN_VISUAL_OCR_INTEGRATION") != "1":
        pytest.skip("set RUN_VISUAL_OCR_INTEGRATION=1 for the real Stage 8 stack")
    video = tmp_path / "fixture.mp4"
    make_fixture_video(video, (("HELLO WORLD", "2"),))
    settings = get_settings()
    storage = S3ObjectStorage(
        endpoint_url=settings.s3_endpoint_url,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key,
        bucket=settings.s3_bucket,
    )
    creator_id, account_id, content_id, asset_id = (uuid4() for _ in range(4))
    key = f"stage-eight/{asset_id}"
    payload = video.read_bytes()
    await storage.put_object(key, video, "video/mp4")
    try:
        async with SessionLocal() as session:
            now = datetime.now(UTC)
            session.add(Creator(id=creator_id, display_name="stage eight"))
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
        client = await Client.connect(
            settings.temporal_target, namespace=settings.temporal_namespace
        )
        queue = f"content-vision-stage-eight-{uuid4()}"
        data = VisualOcrWorkflowInput(asset_id=asset_id)
        launcher = TemporalVisualOcrLauncher(client, task_queue=queue)
        async with build_worker(client, task_queue=queue):
            started = await launcher.start(data)
            assert started.status == ContentTranscriptionLaunchStatus.STARTED
            result = await client.get_workflow_handle(
                started.workflow_id, result_type=VisualOcrResultV1
            ).result()
            completed = await launcher.start(data)
            assert completed.status == ContentTranscriptionLaunchStatus.ALREADY_COMPLETED
        assert result.status == "observed"
        assert result.asset_id == asset_id
        assert result.frames
        assert "HELLO" in result.frames[0].recognized_text
        assert "WORLD" in result.frames[0].recognized_text
        artifact = await SqlAlchemyMediaAnalysisReadRepository().ocr(
            asset_id,
            sha256(payload).hexdigest(),
            1,
            FRAME_SAMPLING_VERSION,
            OCR_VERSION,
            OCR_RUNTIME_ID,
            OCR_CONFIG_VERSION,
            "eng",
        )
        assert artifact is not None and artifact.status == "observed"
        assert tuple(frame.recognized_text for frame in artifact.frames) == tuple(
            frame.recognized_text for frame in result.frames
        )
        assert tuple(str(frame.requested_timestamp_seconds) for frame in artifact.frames) == tuple(
            frame.timestamp_seconds for frame in result.frames
        )
    finally:
        await storage.delete_object(key)
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_transient_ocr_activity_failure_is_retried_by_temporal() -> None:
    if environ.get("RUN_VISUAL_OCR_INTEGRATION") != "1":
        pytest.skip("set RUN_VISUAL_OCR_INTEGRATION=1 for Temporal retry proof")

    class RetryOnceService(ObserveStoredVideoText):
        def __init__(self) -> None:
            self.attempts = 0

        async def execute(self, asset_id: UUID) -> VisualOcrResultV1:
            self.attempts += 1
            if self.attempts == 1:
                raise VisualOcrTransientError("OCR process failed")
            return VisualOcrResultV1(
                schema_version=1,
                status="no_video",
                asset_id=asset_id,
                content_item_id=uuid4(),
                frame_sampling_version=FRAME_SAMPLING_VERSION,
                ocr_version=OCR_VERSION,
                ocr_runtime_id=OCR_RUNTIME_ID,
                ocr_config_version=OCR_CONFIG_VERSION,
                language="eng",
                frames=(),
            )

    service = RetryOnceService()

    class Writer:
        async def ocr(self, data: VisualOcrAnalysisInput) -> None:
            assert data.result.status == "no_video"

    activities = VisualOcrActivities(service, cast(PersistLevelOneMediaAnalyses, Writer()))
    settings = get_settings()
    client = await Client.connect(settings.temporal_target, namespace=settings.temporal_namespace)
    queue = f"content-vision-retry-{uuid4()}"
    async with Worker(
        client,
        task_queue=queue,
        workflows=[VisualOcrWorkflow],
        activities=[
            AnalysisStatusActivities().record_analysis_execution,
            activities.observe_stored_video_text,
        ],
    ):
        result = await client.execute_workflow(
            VisualOcrWorkflow.run,
            VisualOcrWorkflowInput(asset_id=uuid4()),
            id=f"stage-eight-retry-{uuid4()}",
            task_queue=queue,
        )
    assert result.status == "no_video"
    assert service.attempts == 2
