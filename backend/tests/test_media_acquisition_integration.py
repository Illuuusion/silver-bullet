import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from os import environ
from pathlib import Path
from types import TracebackType
from typing import Any, cast
from uuid import UUID, uuid4

import boto3
import pytest
import pytest_asyncio
from botocore.exceptions import ClientError
from sqlalchemy import delete, func, select, text
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.worker import Worker

from app.config import get_settings
from app.content.media_acquisition import (
    AcquireContentMediaAsset,
    AcquireContentMediaAssetInput,
    DownloadedMedia,
    StaleMediaReferenceError,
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
from app.infrastructure.persistence.content_media_asset_uow import (
    SqlAlchemyContentMediaAssetUnitOfWork,
)
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.persistence.social_content import SqlAlchemyContentMediaReferenceRepository
from app.infrastructure.temporal import (
    TemporalAudioMeasurementLauncher,
    TemporalContentPageSyncLauncher,
    TemporalContentTranscriptionLauncher,
    TemporalMediaAcquisitionLauncher,
    TemporalMediaMeasurementLauncher,
    TemporalVisualOcrLauncher,
)
from app.social.models import SocialAccount, SocialPlatform
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.media_acquisition import MediaAcquisitionWorkflow
from app.workflows.media_acquisition_activities import MediaAcquisitionActivities
from app.workflows.media_outbox import (
    MEDIA_ACQUISITION_REQUESTED,
    MEDIA_AUDIO_MEASUREMENT_REQUESTED,
    MEDIA_OCR_REQUESTED,
    MEDIA_TRANSCRIPTION_REQUESTED,
    MEDIA_VIDEO_MEASUREMENT_REQUESTED,
)
from app.workflows.outbox import ContentPageSyncOutboxDispatcher, MediaLauncher

NOW = datetime(2026, 9, 21, tzinfo=UTC)


@dataclass(frozen=True)
class AcquisitionSubject:
    creator_id: UUID
    content_item_id: UUID
    asset_id: UUID
    storage: S3ObjectStorage
    inspector: "MinioInspector"


class MinioInspector:
    def __init__(self, **settings: str) -> None:
        self._bucket = settings["bucket"]
        self._client: Any = cast(
            Any,
            boto3.client(  # pyright: ignore[reportUnknownMemberType]
                "s3",
                endpoint_url=settings["endpoint_url"],
                aws_access_key_id=settings["access_key"],
                aws_secret_access_key=settings["secret_key"],
            ),
        )

    def ensure_bucket(self) -> None:
        try:
            self._client.head_bucket(Bucket=self._bucket)
        except ClientError:
            self._client.create_bucket(Bucket=self._bucket)

    def object_exists(self, key: str) -> bool:
        try:
            self._client.head_object(Bucket=self._bucket, Key=key)
        except ClientError:
            return False
        return True

    def delete_object_if_present(self, key: str) -> None:
        if self.object_exists(key):
            self._client.delete_object(Bucket=self._bucket, Key=key)

    def read_object(self, key: str) -> tuple[bytes, str]:
        response = self._client.get_object(Bucket=self._bucket, Key=key)
        return response["Body"].read(), response["ContentType"]


class ControlledDownloader:
    def __init__(
        self,
        *,
        candidate: bytes,
        temporary_directory: Path,
        started: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
    ) -> None:
        self._candidate = candidate
        self._temporary_directory = temporary_directory
        self._started = started
        self._release = release
        self.calls = 0
        self.paths: list[Path] = []

    async def download(self, source_url: str, media_kind: str) -> DownloadedMedia:
        assert source_url == "https://provider.example/source.mp4"
        assert media_kind == "video"
        self.calls += 1
        path = self._temporary_directory / f"controlled-download-{uuid4()}"
        path.write_bytes(self._candidate)
        self.paths.append(path)
        if self._started is not None:
            self._started.set()
        if self._release is not None:
            await self._release.wait()
        return DownloadedMedia(
            path, "video/mp4", len(self._candidate), sha256(self._candidate).hexdigest()
        )


class CountingS3ObjectStorage(S3ObjectStorage):
    def __init__(self, **kwargs: str) -> None:
        super().__init__(**kwargs)
        self._inspector = MinioInspector(**kwargs)
        self.put_calls: list[str] = []
        self.delete_calls: list[str] = []
        self.object_existed_after_upload = False

    async def put_object(self, key: str, source: Path, content_type: str) -> None:
        await super().put_object(key, source, content_type)
        self.put_calls.append(key)
        self.object_existed_after_upload = await asyncio.to_thread(
            self._inspector.object_exists, key
        )

    async def delete_object(self, key: str) -> None:
        self.delete_calls.append(key)
        await super().delete_object(key)


class DeleteFailingS3ObjectStorage(CountingS3ObjectStorage):
    async def delete_object(self, key: str) -> None:
        self.delete_calls.append(key)
        raise RuntimeError("forced compensation delete failure")


class CommitFailingUnitOfWork(SqlAlchemyContentMediaAssetUnitOfWork):
    async def commit(self) -> None:
        raise RuntimeError("forced database commit failure")


class ObservedAcquisitionUnitOfWork(SqlAlchemyContentMediaAssetUnitOfWork):
    def __init__(self) -> None:
        super().__init__()
        self.backend_pid: int | None = None

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        assert self._session is not None
        backend_pid = await self._session.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(backend_pid, int)
        self.backend_pid = backend_pid
        await super().__aexit__(exc_type, exc_value, traceback)


@pytest_asyncio.fixture
async def acquisition_subject() -> AsyncIterator[AcquisitionSubject]:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL and MinIO integration tests")
    storage_settings = _storage_settings()
    storage = S3ObjectStorage(**storage_settings)
    inspector = MinioInspector(**storage_settings)
    await asyncio.to_thread(inspector.ensure_bucket)
    creator_id, account_id, content_item_id, asset_id = uuid4(), uuid4(), uuid4(), uuid4()
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Media acquisition integration"))
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=NOW,
            )
        )
        await session.flush()
        session.add(
            ContentItem(
                id=content_item_id,
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(content_item_id),
                kind=ContentKind.SHORT_VIDEO,
                raw_payload={},
                fetched_at=NOW,
            )
        )
        session.add(
            ContentMediaAsset(
                id=asset_id,
                content_item_id=content_item_id,
                source_url="https://provider.example/source.mp4",
                acquisition_state=ContentMediaAcquisitionState.REFERENCED,
                media_kind=ContentMediaKind.VIDEO,
            )
        )
        await session.commit()
    try:
        yield AcquisitionSubject(creator_id, content_item_id, asset_id, storage, inspector)
    finally:
        async with SessionLocal() as session:
            assets = (
                await session.scalars(
                    select(ContentMediaAsset).where(
                        ContentMediaAsset.content_item_id == content_item_id
                    )
                )
            ).all()
            for asset in assets:
                if asset.storage_key is not None:
                    await asyncio.to_thread(inspector.delete_object_if_present, asset.storage_key)
            await session.execute(
                delete(OutboxEvent).where(
                    OutboxEvent.aggregate_id.in_([asset.id for asset in assets])
                )
            )
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_postgres_and_minio_acquisition_is_same_row_and_idempotent(
    acquisition_subject: AcquisitionSubject, tmp_path: Path
) -> None:
    source_bytes = b"authoritative-media-bytes"
    downloader = ControlledDownloader(candidate=source_bytes, temporary_directory=tmp_path)
    storage = CountingS3ObjectStorage(**_storage_settings())
    service = AcquireContentMediaAsset(SqlAlchemyContentMediaAssetUnitOfWork(), downloader, storage)
    command = AcquireContentMediaAssetInput(
        acquisition_subject.creator_id, acquisition_subject.asset_id
    )

    stored = await service.execute(command)
    persisted = await _persisted_asset(acquisition_subject.asset_id)
    assert stored.storage_key is not None
    object_bytes, content_type = await asyncio.to_thread(
        acquisition_subject.inspector.read_object, stored.storage_key
    )

    assert stored.id == persisted.id == acquisition_subject.asset_id
    assert persisted.acquisition_state == ContentMediaAcquisitionState.STORED
    assert persisted.storage_key is not None
    assert persisted.storage_key.startswith(
        f"content/{acquisition_subject.content_item_id}/{acquisition_subject.asset_id}/attempt/"
    )
    assert persisted.source_url == "https://provider.example/source.mp4"
    assert persisted.content_item_id == acquisition_subject.content_item_id
    assert persisted.media_kind == ContentMediaKind.VIDEO
    assert persisted.content_type == content_type == "video/mp4"
    assert persisted.sha256 == sha256(object_bytes).hexdigest()
    assert persisted.byte_size == len(object_bytes)
    assert object_bytes == source_bytes
    assert await _asset_count(acquisition_subject.asset_id) == 1
    assert downloader.calls == len(storage.put_calls) == 1
    assert all(not path.exists() for path in downloader.paths)
    async with SessionLocal() as session:
        intents = (
            await session.scalars(
                select(OutboxEvent).where(OutboxEvent.aggregate_id == acquisition_subject.asset_id)
            )
        ).all()
    assert {intent.event_type for intent in intents} == {
        MEDIA_VIDEO_MEASUREMENT_REQUESTED,
        MEDIA_TRANSCRIPTION_REQUESTED,
        MEDIA_AUDIO_MEASUREMENT_REQUESTED,
        MEDIA_OCR_REQUESTED,
    }
    assert all(
        intent.payload["asset_id"] == str(acquisition_subject.asset_id) for intent in intents
    )
    assert all(intent.deduplication_key for intent in intents)

    repeated = await service.execute(command)
    assert repeated.storage_key is not None
    repeated_object_bytes, _ = await asyncio.to_thread(
        acquisition_subject.inspector.read_object, repeated.storage_key
    )

    assert repeated == stored
    assert repeated_object_bytes == source_bytes
    assert downloader.calls == len(storage.put_calls) == 1
    assert all(not path.exists() for path in downloader.paths)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_postgres_concurrent_acquisitions_keep_one_canonical_object(
    acquisition_subject: AcquisitionSubject, tmp_path: Path
) -> None:
    first_downloader_started, release_first = asyncio.Event(), asyncio.Event()
    first_downloader = ControlledDownloader(
        candidate=b"AAAAAAAA-authoritative",
        temporary_directory=tmp_path,
        started=first_downloader_started,
        release=release_first,
    )
    second_downloader = ControlledDownloader(
        candidate=b"BBBBBBBB-loser",
        temporary_directory=tmp_path,
    )
    first_storage = CountingS3ObjectStorage(**_storage_settings())
    second_storage = CountingS3ObjectStorage(**_storage_settings())
    first_uow = ObservedAcquisitionUnitOfWork()
    first_service = AcquireContentMediaAsset(first_uow, first_downloader, first_storage)
    second_service = AcquireContentMediaAsset(
        SqlAlchemyContentMediaAssetUnitOfWork(), second_downloader, second_storage
    )
    command = AcquireContentMediaAssetInput(
        acquisition_subject.creator_id, acquisition_subject.asset_id
    )

    first_task = asyncio.create_task(first_service.execute(command))
    await asyncio.wait_for(first_downloader_started.wait(), timeout=2)
    assert first_uow.backend_pid is not None
    async with SessionLocal() as session:
        state = await session.scalar(
            text("SELECT state FROM pg_stat_activity WHERE pid = :pid"),
            {"pid": first_uow.backend_pid},
        )
    assert state != "idle in transaction"
    second_task = asyncio.create_task(second_service.execute(command))
    second_result = await asyncio.wait_for(second_task, timeout=5)
    assert second_result.storage_key == second_storage.put_calls[0]
    release_first.set()
    first_result = await asyncio.wait_for(first_task, timeout=5)
    persisted = await _persisted_asset(acquisition_subject.asset_id)
    assert persisted.storage_key is not None
    object_bytes, _ = await asyncio.to_thread(
        acquisition_subject.inspector.read_object, persisted.storage_key
    )

    assert first_result.id == second_result.id == persisted.id == acquisition_subject.asset_id
    assert await _asset_count(acquisition_subject.asset_id) == 1
    assert first_downloader.calls == len(first_storage.put_calls) == 1
    assert second_downloader.calls == len(second_storage.put_calls) == 1
    assert first_storage.delete_calls == first_storage.put_calls
    assert object_bytes == b"BBBBBBBB-loser"
    assert persisted.sha256 == sha256(object_bytes).hexdigest()
    assert persisted.byte_size == len(object_bytes)
    assert all(not path.exists() for path in first_downloader.paths)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("return_to_original_source", [False, True])
async def test_rotated_reference_rejects_stale_uploaded_bytes(
    acquisition_subject: AcquisitionSubject, tmp_path: Path, return_to_original_source: bool
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    downloader = ControlledDownloader(
        candidate=b"stale-source-a",
        temporary_directory=tmp_path,
        started=started,
        release=release,
    )
    storage = CountingS3ObjectStorage(**_storage_settings())
    service = AcquireContentMediaAsset(SqlAlchemyContentMediaAssetUnitOfWork(), downloader, storage)
    task = asyncio.create_task(
        service.execute(
            AcquireContentMediaAssetInput(
                acquisition_subject.creator_id, acquisition_subject.asset_id
            )
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    async with SessionLocal() as session:
        await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
            acquisition_subject.content_item_id, "video", "https://provider.example/source-b.mp4"
        )
        await session.commit()
    if return_to_original_source:
        async with SessionLocal() as session:
            await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
                acquisition_subject.content_item_id,
                "video",
                "https://provider.example/source.mp4",
            )
            await session.commit()
    release.set()
    with pytest.raises(StaleMediaReferenceError):
        await asyncio.wait_for(task, timeout=5)
    persisted = await _persisted_asset(acquisition_subject.asset_id)
    assert persisted.acquisition_state == ContentMediaAcquisitionState.REFERENCED
    assert persisted.source_url == (
        "https://provider.example/source.mp4"
        if return_to_original_source
        else "https://provider.example/source-b.mp4"
    )
    assert persisted.source_revision == (3 if return_to_original_source else 2)
    assert persisted.storage_key is None
    assert storage.delete_calls == storage.put_calls


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malformed_case",
    [
        "array",
        "string",
        "number",
        "null",
        "missing",
        "invalid_uuid",
        "invalid_revision",
        "boolean_revision",
        "video_version",
        "stt_model",
        "audio_version",
        "ocr_version",
    ],
)
async def test_malformed_media_event_does_not_stop_other_dispatch(
    acquisition_subject: AcquisitionSubject,
    malformed_case: str,
) -> None:
    class Recorder:
        def __init__(self) -> None:
            self.calls: list[Any] = []

        async def start(self, data: Any) -> object:
            self.calls.append(data)
            return "started"

    malformed_id, valid_id = uuid4(), uuid4()
    asset_id = str(acquisition_subject.asset_id)
    invalid_payloads: dict[str, tuple[str, object]] = {
        "array": (MEDIA_ACQUISITION_REQUESTED, [asset_id]),
        "string": (MEDIA_ACQUISITION_REQUESTED, asset_id),
        "number": (MEDIA_ACQUISITION_REQUESTED, 7),
        "null": (MEDIA_ACQUISITION_REQUESTED, None),
        "missing": (MEDIA_ACQUISITION_REQUESTED, {}),
        "invalid_uuid": (
            MEDIA_ACQUISITION_REQUESTED,
            {"asset_id": "invalid", "source_revision": 1},
        ),
        "invalid_revision": (
            MEDIA_ACQUISITION_REQUESTED,
            {"asset_id": asset_id, "source_revision": "1"},
        ),
        "boolean_revision": (
            MEDIA_ACQUISITION_REQUESTED,
            {"asset_id": asset_id, "source_revision": True},
        ),
        "video_version": (
            MEDIA_VIDEO_MEASUREMENT_REQUESTED,
            {"asset_id": asset_id, "measurement_version": []},
        ),
        "stt_model": (
            MEDIA_TRANSCRIPTION_REQUESTED,
            {"asset_id": asset_id, "stt_version": 1, "model_id": [], "config_version": "v1"},
        ),
        "audio_version": (
            MEDIA_AUDIO_MEASUREMENT_REQUESTED,
            {"asset_id": asset_id, "measurement_version": False},
        ),
        "ocr_version": (
            MEDIA_OCR_REQUESTED,
            {
                "asset_id": asset_id,
                "frame_sampling_version": "1",
                "ocr_version": 1,
                "ocr_runtime_id": "runtime",
                "ocr_config_version": "v1",
            },
        ),
    }
    malformed_type, malformed_payload = invalid_payloads[malformed_case]
    async with SessionLocal() as session:
        session.add_all(
            [
                OutboxEvent(
                    id=malformed_id,
                    event_type=malformed_type,
                    aggregate_id=acquisition_subject.asset_id,
                    payload=cast(Any, malformed_payload),
                    deduplication_key=f"malformed:{malformed_id}",
                    created_at=NOW,
                ),
                OutboxEvent(
                    id=valid_id,
                    event_type=MEDIA_ACQUISITION_REQUESTED,
                    aggregate_id=acquisition_subject.asset_id,
                    payload={"asset_id": asset_id, "source_revision": 1},
                    deduplication_key=f"valid:{valid_id}",
                ),
            ]
        )
        await session.commit()
    recorder = Recorder()
    dispatcher = ContentPageSyncOutboxDispatcher(
        cast(Any, None),
        media_launchers={
            MEDIA_ACQUISITION_REQUESTED: recorder,
            MEDIA_VIDEO_MEASUREMENT_REQUESTED: recorder,
            MEDIA_TRANSCRIPTION_REQUESTED: recorder,
            MEDIA_AUDIO_MEASUREMENT_REQUESTED: recorder,
            MEDIA_OCR_REQUESTED: recorder,
        },
        aggregate_id=acquisition_subject.asset_id,
    )
    assert not await dispatcher.dispatch_once()
    assert await dispatcher.dispatch_once()
    async with SessionLocal() as session:
        malformed = await session.get(OutboxEvent, malformed_id)
        valid = await session.get(OutboxEvent, valid_id)
    assert malformed is not None and malformed.last_error == "permanent:invalid_media_payload"
    assert malformed.available_at.year == 9999
    assert malformed.dispatched_at is None
    assert malformed.claim_token is None
    assert malformed.attempt_count == 1
    assert valid is not None and valid.dispatched_at is not None
    assert len(recorder.calls) == 1


@pytest.mark.integration
@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_stored_video_outbox_dispatch_reaches_all_four_temporal_workflows(
    acquisition_subject: AcquisitionSubject, tmp_path: Path
) -> None:
    async with SessionLocal() as session:
        await session.execute(
            delete(ContentMediaAsset).where(ContentMediaAsset.id == acquisition_subject.asset_id)
        )
        await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
            acquisition_subject.content_item_id, "video", "https://provider.example/source.mp4"
        )
        asset_id = await session.scalar(
            select(ContentMediaAsset.id).where(
                ContentMediaAsset.content_item_id == acquisition_subject.content_item_id
            )
        )
        assert asset_id is not None
        await session.commit()
    settings = get_settings()
    client = await Client.connect(settings.temporal_target, namespace=settings.temporal_namespace)
    acquisition_queue = f"stage-8-6-acquisition-{uuid4()}"
    acquisition_activity = MediaAcquisitionActivities(
        AcquireContentMediaAsset(
            SqlAlchemyContentMediaAssetUnitOfWork(),
            ControlledDownloader(candidate=b"dispatch-fixture", temporary_directory=tmp_path),
            acquisition_subject.storage,
        )
    )
    acquisition_dispatcher = ContentPageSyncOutboxDispatcher(
        TemporalContentPageSyncLauncher(client),
        media_launchers={
            MEDIA_ACQUISITION_REQUESTED: TemporalMediaAcquisitionLauncher(client, acquisition_queue)
        },
        aggregate_id=asset_id,
    )
    async with Worker(
        client,
        task_queue=acquisition_queue,
        workflows=[MediaAcquisitionWorkflow],
        activities=[
            AnalysisStatusActivities().record_analysis_execution,
            acquisition_activity.acquire_content_media_asset,
        ],
    ):
        assert await acquisition_dispatcher.dispatch_once()
        async with SessionLocal() as session:
            acquisition_intent = await session.scalar(
                select(OutboxEvent).where(
                    OutboxEvent.aggregate_id == asset_id,
                    OutboxEvent.event_type == MEDIA_ACQUISITION_REQUESTED,
                )
            )
        assert acquisition_intent is not None
        await client.get_workflow_handle(acquisition_intent.deduplication_key).result()
    assert (
        await _persisted_asset(asset_id)
    ).acquisition_state == ContentMediaAcquisitionState.STORED
    queue = f"stage-8-6-dispatch-{uuid4()}"
    launchers: dict[str, MediaLauncher] = {
        MEDIA_VIDEO_MEASUREMENT_REQUESTED: TemporalMediaMeasurementLauncher(client, queue),
        MEDIA_TRANSCRIPTION_REQUESTED: TemporalContentTranscriptionLauncher(client, queue),
        MEDIA_AUDIO_MEASUREMENT_REQUESTED: TemporalAudioMeasurementLauncher(client, queue),
        MEDIA_OCR_REQUESTED: TemporalVisualOcrLauncher(client, queue),
    }
    dispatcher_a = ContentPageSyncOutboxDispatcher(
        TemporalContentPageSyncLauncher(client),
        media_launchers=launchers,
        aggregate_id=asset_id,
    )
    dispatcher_b = ContentPageSyncOutboxDispatcher(
        TemporalContentPageSyncLauncher(client),
        media_launchers=launchers,
        aggregate_id=asset_id,
    )
    try:
        for _ in range(2):
            assert all(
                await asyncio.gather(dispatcher_a.dispatch_once(), dispatcher_b.dispatch_once())
            )
        async with SessionLocal() as session:
            intents = (
                await session.scalars(
                    select(OutboxEvent).where(OutboxEvent.aggregate_id == asset_id)
                )
            ).all()
        assert len(intents) == 5
        assert all(intent.dispatched_at is not None for intent in intents)
        for intent in intents:
            if intent.event_type == MEDIA_ACQUISITION_REQUESTED:
                continue
            description = await client.get_workflow_handle(intent.deduplication_key).describe()
            assert description.status == WorkflowExecutionStatus.RUNNING
    finally:
        async with SessionLocal() as session:
            intents = (
                await session.scalars(
                    select(OutboxEvent).where(OutboxEvent.aggregate_id == asset_id)
                )
            ).all()
        for intent in intents:
            if (
                intent.dispatched_at is not None
                and intent.event_type != MEDIA_ACQUISITION_REQUESTED
            ):
                await client.get_workflow_handle(intent.deduplication_key).terminate()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_minio_upload_is_compensated_when_database_commit_fails(
    acquisition_subject: AcquisitionSubject, tmp_path: Path
) -> None:
    downloader = ControlledDownloader(candidate=b"cleanup-success", temporary_directory=tmp_path)
    storage = CountingS3ObjectStorage(**_storage_settings())
    service = AcquireContentMediaAsset(CommitFailingUnitOfWork(), downloader, storage)

    with pytest.raises(RuntimeError, match="forced database commit failure") as raised:
        await service.execute(
            AcquireContentMediaAssetInput(
                acquisition_subject.creator_id, acquisition_subject.asset_id
            )
        )

    persisted = await _persisted_asset(acquisition_subject.asset_id)
    key = storage.put_calls[0]
    assert "forced database commit failure" in str(raised.value)
    assert storage.object_existed_after_upload
    assert storage.put_calls == storage.delete_calls == [key]
    assert not await asyncio.to_thread(acquisition_subject.inspector.object_exists, key)
    assert persisted.acquisition_state == ContentMediaAcquisitionState.REFERENCED
    assert persisted.storage_key is None
    async with SessionLocal() as session:
        intents = (
            await session.scalars(
                select(OutboxEvent).where(OutboxEvent.aggregate_id == acquisition_subject.asset_id)
            )
        ).all()
    assert intents == []
    assert all(not path.exists() for path in downloader.paths)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_compensation_delete_failure_does_not_mask_database_error_or_leak_url(
    acquisition_subject: AcquisitionSubject, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    downloader = ControlledDownloader(candidate=b"cleanup-failure", temporary_directory=tmp_path)
    storage = DeleteFailingS3ObjectStorage(**_storage_settings())
    service = AcquireContentMediaAsset(CommitFailingUnitOfWork(), downloader, storage)

    with pytest.raises(RuntimeError, match="forced database commit failure") as raised:
        await service.execute(
            AcquireContentMediaAssetInput(
                acquisition_subject.creator_id, acquisition_subject.asset_id
            )
        )

    assert "forced database commit failure" in str(raised.value)
    assert storage.object_existed_after_upload
    key = storage.put_calls[0]
    assert storage.delete_calls == [key]
    assert await asyncio.to_thread(acquisition_subject.inspector.object_exists, key)
    record = next(
        record
        for record in caplog.records
        if record.message == "media acquisition compensation failed"
    )
    assert record.__dict__["asset_id"] == str(acquisition_subject.asset_id)
    assert record.__dict__["storage_key"] == key
    assert "https://provider.example/source.mp4" not in caplog.text
    assert all(not path.exists() for path in downloader.paths)


def _storage_settings() -> dict[str, str]:
    settings = get_settings()
    return {
        "endpoint_url": settings.s3_endpoint_url,
        "access_key": settings.s3_access_key,
        "secret_key": settings.s3_secret_key,
        "bucket": settings.s3_bucket,
    }


async def _persisted_asset(asset_id: UUID) -> ContentMediaAsset:
    async with SessionLocal() as session:
        asset = await session.get(ContentMediaAsset, asset_id)
    assert asset is not None
    return asset


async def _asset_count(asset_id: UUID) -> int:
    async with SessionLocal() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(ContentMediaAsset)
            .where(ContentMediaAsset.id == asset_id)
        )
    assert isinstance(count, int)
    return count
