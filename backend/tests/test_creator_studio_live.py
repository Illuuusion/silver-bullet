"""Opt-in real local pipeline on disposable services and synthesized media only."""

import asyncio
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any, cast
from uuid import UUID, uuid4

import boto3
import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url
from temporalio.client import Client
from temporalio.worker import Worker

from app.config import get_settings
from app.content.media_acquisition import AcquireContentMediaAsset
from app.content.models import ContentItem, ContentKind, ContentMediaAsset, ContentTranscript
from app.creator_studio.contracts import Generate, SaveNote
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.object_storage import S3ObjectStorage
from app.infrastructure.persistence.content_media_asset_uow import (
    SqlAlchemyContentMediaAssetUnitOfWork,
)
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.infrastructure.persistence.social_content import SqlAlchemyContentMediaReferenceRepository
from app.infrastructure.persistence.studio_models import StudioJob
from app.infrastructure.temporal import (
    TemporalContentPageSyncLauncher,
    TemporalMediaAcquisitionLauncher,
)
from app.social.models import SocialAccount, SocialPlatform
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.creator_studio import CreatorStudioWorkflow, StudioInput
from app.workflows.creator_studio_activities import StudioActivities, StudioLauncher
from app.workflows.media_acquisition import MediaAcquisitionWorkflow
from app.workflows.media_acquisition_activities import MediaAcquisitionActivities
from app.workflows.outbox import ContentPageSyncOutboxDispatcher
from test_identity_integration import authenticate, signup
from test_media_acquisition_integration import ControlledDownloader
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_visual_ocr import make_fixture_video

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_synthetic_full_studio_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.environ.get("RUN_CREATOR_STUDIO_LIVE") != "1":
        pytest.skip("Explicit disposable local Studio acceptance only")
    settings = get_settings()
    if make_url(settings.database_url).database != "studio_disposable":
        pytest.fail("Live Studio test requires the disposable studio_disposable database")
    if not settings.creator_studio_speech_model_path:
        pytest.fail("Synthetic live test requires the reviewed multilingual Studio model")
    db = MigrationDatabase(settings.database_url, SessionLocal, engine)
    issued = await signup(db, f"studio-{uuid4().hex}@example.invalid")
    principal = await authenticate(db, issued)
    monkeypatch.setenv("APP_CREATOR_STUDIO_ENABLED", "true")
    monkeypatch.setenv("APP_LLM_PROVIDER", "disabled")
    monkeypatch.setenv("APP_CREATOR_PROCESSING_ENABLED", "true")
    monkeypatch.setenv("APP_CREATOR_STUDIO_OWNER_ID", str(issued.session.user_id))
    get_settings.cache_clear()
    settings = get_settings()
    silent, speech, video = tmp_path / "silent.mp4", tmp_path / "speech.aiff", tmp_path / "reel.mp4"
    make_fixture_video(silent, (("HELLO WORLD", "4"), ("TEST", "4")))
    subprocess.run(
        [
            "say",
            "-v",
            "Milena",
            "-o",
            str(speech),
            "Сегодня мы снимаем короткое видео. Проверьте свет и звук.",
        ],
        check=True,
        timeout=30,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-i",
            str(silent),
            "-i",
            str(speech),
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-shortest",
            str(video),
        ],
        check=True,
        timeout=30,
    )
    s3: Any = cast(
        Any,
        boto3.client(  # pyright: ignore[reportUnknownMemberType]
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key,
        ),
    )
    await asyncio.to_thread(s3.create_bucket, Bucket=settings.s3_bucket)
    storage = S3ObjectStorage(
        endpoint_url=settings.s3_endpoint_url,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key,
        bucket=settings.s3_bucket,
    )
    account_id, item_id = uuid4(), uuid4()
    async with SessionLocal.begin() as session:
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=principal.creator.id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
        )
        await session.flush()
        session.add(
            ContentItem(
                id=item_id,
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(item_id),
                kind=ContentKind.SHORT_VIDEO,
                caption="Synthetic HELLO WORLD test; no personal content",
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
        )
        await session.flush()
        await SqlAlchemyContentMediaReferenceRepository(session).upsert_reference(
            item_id, "video", "https://provider.example/source.mp4"
        )
    service = CreatorStudio()
    profiles = await service.analyze(principal, account_id, [item_id])
    client = await Client.connect(settings.temporal_target)
    activities = StudioActivities(service)
    downloader = ControlledDownloader(candidate=video.read_bytes(), temporary_directory=tmp_path)
    acquisition = MediaAcquisitionActivities(
        AcquireContentMediaAsset(SqlAlchemyContentMediaAssetUnitOfWork(), downloader, storage)
    )
    media_queue, studio_queue = f"media-{uuid4()}", f"studio-{uuid4()}"
    dispatcher = ContentPageSyncOutboxDispatcher(
        TemporalContentPageSyncLauncher(client),
        media_launchers={
            "media.acquisition.requested": TemporalMediaAcquisitionLauncher(client, media_queue)
        },
        studio_launcher=StudioLauncher(client, studio_queue),
    )

    async def finish(job_id: UUID) -> StudioJob:
        async with asyncio.timeout(600):
            while True:
                await dispatcher.dispatch_once()
                async with SessionLocal() as session:
                    row = await session.get(StudioJob, job_id)
                    assert row is not None
                    if row.state not in {"queued", "processing"}:
                        assert row.state in {"completed", "partial", "metadata_only"}, row.error
                        return row
                await asyncio.sleep(0.2)

    async with (
        Worker(
            client,
            task_queue=media_queue,
            workflows=[MediaAcquisitionWorkflow],
            activities=[
                AnalysisStatusActivities().record_analysis_execution,
                acquisition.acquire_content_media_asset,
            ],
            max_concurrent_activities=1,
        ),
        Worker(
            client,
            task_queue=studio_queue,
            workflows=[CreatorStudioWorkflow],
            activities=[activities.execute, activities.fail],
            max_concurrent_activities=1,
        ),
    ):
        started = monotonic()
        profile_job = await finish(profiles[0]["id"])
        profile_seconds = monotonic() - started
        summary = await service.reels(principal, account_id)
        reels = summary["items"]
        assert reels[0]["profile_id"] == str(profile_job.result_id)
        profile = reels[0]["profile"]
        assert profile["observations"]["frames"] and profile["provenance"]["model"] == "gemma4:12b"
        assert any("HELLO" in row["ocr_text"] for row in profile["observations"]["frames"])
        async with SessionLocal() as session:
            transcript = await session.scalar(
                select(ContentTranscript)
                .join(ContentMediaAsset, ContentTranscript.media_asset_id == ContentMediaAsset.id)
                .where(ContentMediaAsset.content_item_id == item_id)
            )
            assert transcript is not None and transcript.origin == "stt" and transcript.text.strip()
            assert transcript.language == "ru" and transcript.model_id == "whisper.cpp-small"
        assert (await service.analyze(principal, account_id, [item_id]))[0]["id"] == profiles[0][
            "id"
        ]
        async with SessionLocal() as session:
            asset = await session.scalar(
                select(ContentMediaAsset).where(ContentMediaAsset.content_item_id == item_id)
            )
            assert asset is not None and asset.acquisition_state == "stored"
        assert downloader.calls == 1
        note = await service.save_note(
            principal,
            SaveNote(note="Хочу смешную сценку о привычке забывать полить цветок", language="ru"),
        )
        generated = await service.generate(
            principal, note["id"], Generate(command_id=uuid4(), version=1)
        )
        started = monotonic()
        await finish(generated["id"])
        generation_seconds = monotonic() - started
        detail = await service.detail(principal, note["id"])
        assert detail["revisions"][0]["personalization"] == "video_interpretations"
        edited = await service.generate(
            principal,
            note["id"],
            Generate(
                command_id=uuid4(),
                version=1,
                parent_revision=detail["revisions"][0]["id"],
                feedback="Сократи до 20 секунд. Без разговора с камерой.",
            ),
        )
        started = monotonic()
        await finish(edited["id"])
        edit_seconds = monotonic() - started
        reopened = await service.detail(principal, note["id"])
        assert [revision["version"] for revision in reopened["revisions"]] == [1, 2]
        # Outbox re-delivery of completed workflow must remain an acknowledged no-op.
        assert (
            await StudioLauncher(client, studio_queue).start(StudioInput(job_id=edited["id"]))
            == f"studio:{edited['id']}"
        )
        print(
            json.dumps(
                {
                    "synthetic_only": True,
                    "profile_seconds": round(profile_seconds, 3),
                    "generation_seconds": round(generation_seconds, 3),
                    "edit_seconds": round(edit_seconds, 3),
                    "readiness": profile_job.state,
                    "provider_downloads": downloader.calls,
                    "references": reopened["revisions"][0]["script"]["reference_ids"],
                },
                default=str,
            )
        )
    get_settings.cache_clear()
