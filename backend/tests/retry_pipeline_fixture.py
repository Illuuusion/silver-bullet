"""Test-only synthetic bytes/computation at ports; production handoff and workflows.

Never imported by HTTP/worker composition. Canonical artifact writes and Stage 16D
assembly are real, with no database edits after retry acceptance.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import cast
from uuid import UUID, uuid4

from temporalio.client import Client
from temporalio.worker import Worker

from app.content.media_acquisition import AcquireContentMediaAsset, DownloadedMedia
from app.content.media_analysis_artifacts import PersistLevelOneMediaAnalyses, VideoAnalysisInput
from app.content.media_measurements import MeasureStoredVideoTechnicalMetadata
from app.infrastructure.persistence.content_media_asset_uow import (
    SqlAlchemyContentMediaAssetUnitOfWork,
)
from app.infrastructure.persistence.media_analysis_artifacts import (
    SqlAlchemyMediaAnalysisRepository,
)
from app.infrastructure.persistence.media_measurement_assets import (
    SqlAlchemyMediaMeasurementAssetInspector,
)
from app.infrastructure.persistence.representation_assembly import DispatchRepresentationAssembly
from app.infrastructure.temporal import (
    TemporalMediaAcquisitionLauncher,
    TemporalMediaMeasurementLauncher,
)
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.media_acquisition import MediaAcquisitionWorkflow
from app.workflows.media_acquisition_activities import MediaAcquisitionActivities
from app.workflows.media_measurement import MediaMeasurementWorkflow
from app.workflows.media_measurement_activities import MeasureStoredVideoTechnicalActivities
from app.workflows.media_outbox import (
    MEDIA_ACQUISITION_REQUESTED,
    MEDIA_VIDEO_MEASUREMENT_REQUESTED,
)
from app.workflows.outbox import ContentPageSyncOutboxDispatcher
from test_media_analysis_artifacts_integration import MigrationDatabase, video_input


class SyntheticDownloader:
    def __init__(self, entered: asyncio.Event, release: asyncio.Event) -> None:
        self.entered, self.release = entered, release
        self.calls = 0

    async def download(self, source_url: str, media_kind: str) -> DownloadedMedia:
        assert source_url.startswith("https://media.example.invalid/") and media_kind == "video"
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        with NamedTemporaryFile(delete=False) as output:
            output.write(b"synthetic")
            path = Path(output.name)
        return DownloadedMedia(path, "video/mp4", 9, "a" * 64)


class SyntheticStorage:
    async def put_object(self, key: str, source: Path, content_type: str) -> None:
        assert source.read_bytes() == b"synthetic" and content_type == "video/mp4"

    async def delete_object(self, key: str) -> None:
        pass


class NoProvider:
    async def start(self, data: object) -> str:
        raise AssertionError("No provider work")


@asynccontextmanager
async def recovery_workers(
    db: MigrationDatabase,
    asset_id: UUID,
    *,
    video_gate: tuple[asyncio.Event, asyncio.Event] | None = None,
) -> AsyncGenerator[tuple[ContentPageSyncOutboxDispatcher, asyncio.Event, asyncio.Event, Client]]:
    client = await Client.connect("localhost:7233")
    queue = f"stage16e-recovery-{uuid4()}"
    entered, release = asyncio.Event(), asyncio.Event()

    # The UoW retains its normal explicit commit; only its session factory changes.
    import app.infrastructure.persistence.content_media_asset_uow as acquisition_uow

    original = acquisition_uow.SessionLocal
    acquisition_uow.SessionLocal = db.sessions
    acquire = MediaAcquisitionActivities(
        AcquireContentMediaAsset(
            SqlAlchemyContentMediaAssetUnitOfWork(),
            SyntheticDownloader(entered, release),
            SyntheticStorage(),
        )
    )

    class VideoService:
        async def execute(self, selected: UUID):
            source = await SqlAlchemyMediaMeasurementAssetInspector(db.sessions).inspect(selected)
            assert source is not None and source.acquisition_state == "stored"
            if video_gate is not None:
                video_gate[0].set()
                await video_gate[1].wait()
            data = video_input(selected, version=3)
            return source, data.technical, data.cuts

    class Writer:
        async def video(self, data: VideoAnalysisInput):
            async with db.sessions.begin() as session:
                return await SqlAlchemyMediaAnalysisRepository(session).persist_video(data)

    video = MeasureStoredVideoTechnicalActivities(
        cast(MeasureStoredVideoTechnicalMetadata, VideoService()),
        cast(PersistLevelOneMediaAnalyses, Writer()),
    )
    dispatcher = ContentPageSyncOutboxDispatcher(
        NoProvider(),
        session_factory=db.sessions,
        aggregate_id=asset_id,
        media_launchers={
            MEDIA_ACQUISITION_REQUESTED: TemporalMediaAcquisitionLauncher(client, queue),
            MEDIA_VIDEO_MEASUREMENT_REQUESTED: TemporalMediaMeasurementLauncher(client, queue),
        },
        representation_assembly=DispatchRepresentationAssembly(db.sessions),
    )
    try:
        async with Worker(
            client,
            task_queue=queue,
            workflows=[MediaAcquisitionWorkflow, MediaMeasurementWorkflow],
            activities=[
                AnalysisStatusActivities(db.sessions).record_analysis_execution,
                acquire.acquire_content_media_asset,
                video.measure_stored_video_technical,
            ],
        ):
            try:
                yield dispatcher, entered, release, client
            finally:
                release.set()
                if video_gate is not None:
                    video_gate[1].set()
    finally:
        release.set()
        acquisition_uow.SessionLocal = original
