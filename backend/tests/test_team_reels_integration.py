"""Team catalog -> saved metrics -> Generation, on disposable PostgreSQL only."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update

from app.config import get_settings
from app.content.media_acquisition import DownloadedMedia
from app.content.models import ContentItem, ContentMediaAsset
from app.creator_studio.contracts import Generate, SaveNote, StudioUnavailable
from app.identity.contracts import AuthenticatedCreator
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.infrastructure.persistence.recent_imports import SqlAlchemyRecentImportUnitOfWork
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.persistence.studio_models import ReelProfileRow
from app.infrastructure.platforms.instagram.mock_content import MockInstagramContentProvider
from app.infrastructure.reel_thumbnails import ReadReelThumbnail
from app.operations.team_catalog import fresh_catalog_events
from app.social.application.errors import ContentSyncError
from app.social.application.recent_import import RecentContentImport
from app.social.import_models import RecentContentImport as ImportRow
from app.workflows.outbox import ContentPageSyncOutboxDispatcher
from test_browser_connections_integration import BASIC, INSIGHTS, connect, setup
from test_identity_integration import authenticate
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_recent_import_integration import context, finish
from test_reel_thumbnails_integration import Storage

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("revoke", [False, True])
async def test_team_cover_ownership_and_authorization_fence(
    isolated_migration_db: MigrationDatabase, tmp_path: Path, revoke: bool
) -> None:
    db = isolated_migration_db
    connections, actor, _, oauth, persistence, _ = await setup(db)
    connected = await connect(connections, actor, oauth)
    assert connected.social_account_id and connected.connection_id
    async with db.sessions.begin() as session:
        item = ContentItem(
            social_account_id=connected.social_account_id,
            platform="instagram",
            external_content_id="team-cover",
            kind="short_video",
            raw_payload={},
            fetched_at=datetime.now(UTC),
        )
        session.add(item)
        await session.flush()
        session.add(
            ContentMediaAsset(
                content_item_id=item.id,
                media_kind="image",
                acquisition_state="referenced",
                source_url="https://synthetic.cdninstagram.com/cover.jpg",
            )
        )
        content_id = item.id
    calls: list[str] = []

    class Downloader:
        async def download(self, source_url: str, media_kind: str) -> DownloadedMedia:
            assert media_kind == "image"
            calls.append(source_url)
            if revoke:
                assert connected.connection_id
                await persistence.disconnect(actor, "instagram", connected.connection_id)
            path = tmp_path / "synthetic-cover.jpg"
            path.write_bytes(b"synthetic-jpeg")
            return DownloadedMedia(path, "image/jpeg", 14, sha256(path.read_bytes()).hexdigest())

    reader = ReadReelThumbnail(
        Storage(), db.sessions, provider_covers=True, downloader=Downloader()
    )
    assert await reader.execute(uuid4(), content_id, connected.social_account_id) is None
    assert not calls
    result = await reader.execute(actor.creator_id, content_id, connected.social_account_id)
    assert result == (None if revoke else (b"synthetic-jpeg", "image/jpeg"))
    assert len(calls) == 1
    assert not (tmp_path / "synthetic-cover.jpg").exists()


@pytest.mark.parametrize("unsafe", [False, True])
async def test_catalog_dispatch_leaves_28_held_events_untouched(
    isolated_migration_db: MigrationDatabase, unsafe: bool
) -> None:
    db = isolated_migration_db
    creator, account, _, build = await context(db)
    async with db.sessions() as session:
        boundary = await session.scalar(select(func.clock_timestamp()))
    assert boundary is not None
    run = await build().start(creator, account, catalog_only=True)
    assert run.import_id
    async with db.sessions.begin() as session:
        for index in range(28):
            session.add(
                OutboxEvent(
                    event_type="media.acquisition.requested",
                    aggregate_id=uuid4(),
                    payload={},
                    deduplication_key=f"held-{index}",
                )
            )
        session.add(
            OutboxEvent(
                event_type="social.recent_import.requested",
                aggregate_id=account,
                payload={"import_id": str(run.import_id)},
                deduplication_key="old-command",
                created_at=boundary - timedelta(days=1),
            )
        )
        if unsafe:
            await session.execute(
                update(ImportRow)
                .where(ImportRow.id == run.import_id)
                .values(
                    full_history=True,
                )
            )
    calls: list[Any] = []

    class Launcher:
        async def start(self, data: Any) -> str:
            calls.append(data)
            return "synthetic-test-launch"

    dispatcher = ContentPageSyncOutboxDispatcher(
        Launcher(),
        recent_import_launcher=Launcher(),
        session_factory=db.sessions,
        eligibility=lambda _now: fresh_catalog_events(boundary),
    )
    assert await dispatcher.dispatch_once() is not unsafe
    assert not await dispatcher.dispatch_once()
    assert len(calls) == (0 if unsafe else 1)
    async with db.sessions() as session:
        held = list(
            await session.scalars(
                select(OutboxEvent).where(
                    OutboxEvent.deduplication_key.like("held-%"),
                )
            )
        )
        assert len(held) == 28
        assert all(row.attempt_count == 0 and row.dispatched_at is None for row in held)


async def test_metrics_profile_is_private_idempotent_and_used_for_generation(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    settings = get_settings().model_copy(
        update={
            "closed_team_test_enabled": True,
            "creator_studio_multi_user_enabled": True,
        }
    )
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    monkeypatch.setattr(
        "app.infrastructure.persistence.recent_imports.get_settings", lambda: settings
    )
    principals: list[AuthenticatedCreator] = []
    builders: list[RecentContentImport] = []
    for index in range(3):
        connections, actor, vault, oauth, _, issued = await setup(
            db, email=f"team-reels-{index}@example.com", subject=f"team-reels-{index}"
        )
        connected = await connect(connections, actor, oauth)
        assert connected.social_account_id
        principals.append(
            replace(
                await authenticate(db, issued),
                social_account_id=connected.social_account_id,
            )
        )
        builders.append(
            RecentContentImport(
                vault,
                MockInstagramContentProvider(),
                SqlAlchemyRecentImportUnitOfWork(db.sessions),
                basic_scope=BASIC,
                insights_scope=INSIGHTS,
            )
        )
    starts = await asyncio.gather(
        *(
            builder.start(
                principal.creator.id, cast(UUID, principal.social_account_id), catalog_only=True
            )
            for builder, principal in zip(builders, principals, strict=True)
        ),
        return_exceptions=True,
    )
    admitted = [i for i, result in enumerate(starts) if not isinstance(result, BaseException)]
    assert len(admitted) == 2
    assert sum(isinstance(result, ContentSyncError) for result in starts) == 1
    for index in admitted:
        principal, builder = principals[index], builders[index]
        run = await builder.status(principal.creator.id, cast(UUID, principal.social_account_id))
        assert run.import_id
        await finish(builder, run.import_id)
    a, b = (principals[index] for index in admitted)
    service = CreatorStudio(db.sessions)
    async with db.sessions() as session:
        item = await session.scalar(
            select(ContentItem).where(
                ContentItem.social_account_id == cast(UUID, a.social_account_id),
                ContentItem.caption.is_not(None),
            )
        )
        assert item
        content_id, caption = item.id, item.caption
        before = await session.scalar(select(func.count()).select_from(ContentItem))
    results = await asyncio.gather(
        *(service.analyze_metrics(a, cast(UUID, a.social_account_id), content_id) for _ in range(2))
    )
    assert results[0]["id"] == results[1]["id"]
    with pytest.raises(StudioUnavailable):
        await service.analyze_metrics(b, cast(UUID, a.social_account_id), content_id)
    with pytest.raises(StudioUnavailable):
        await service.analyze_metrics(b, cast(UUID, b.social_account_id), content_id)
    note = await service.save_note(a, SaveNote(note=caption or "", language="en"))
    generated = await service.generate(a, note["id"], Generate(command_id=uuid4(), version=1))
    job = await service.load_job(generated["id"])
    assert job and job.request["sources"]
    profile = job.request["sources"][0]["profile"]
    assert profile["readiness"] == "metadata_only"
    assert profile["statistical_facts"]
    assert all(
        value is None for key, value in profile["ai_hypotheses"].items() if key != "unknown_fields"
    )
    assert profile["observations"]["analysis"] == "stored_metrics_only"
    index = admitted[0]
    again = await builders[index].start(
        a.creator.id, cast(UUID, a.social_account_id), catalog_only=True
    )
    assert again.import_id
    await finish(builders[index], again.import_id)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == before
        assert await session.scalar(select(func.count()).select_from(ReelProfileRow)) == 1
        assert not await session.scalar(
            select(OutboxEvent.id)
            .where(
                OutboxEvent.event_type.in_(
                    [
                        "media.acquisition.requested",
                        "media.transcription.requested",
                        "media.ocr.requested",
                    ]
                )
            )
            .limit(1)
        )
