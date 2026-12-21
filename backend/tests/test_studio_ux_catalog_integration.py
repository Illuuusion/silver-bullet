"""Synthetic data only; each test owns and drops its disposable migrated database."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

from app.config import get_settings
from app.content.models import ContentItem, ContentMediaAsset, MetricSnapshot
from app.creator_studio.contracts import Generate, SaveNote, StudioUnavailable
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.infrastructure.persistence.recent_imports import SqlAlchemyRecentImportUnitOfWork
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.persistence.studio_models import ScriptRevision, StudioJob, StudioNote
from app.infrastructure.pilot_insights import ReadPilotInsights
from app.infrastructure.platforms.instagram.mock_content import MockInstagramContentProvider
from app.social.application.content_listing_dtos import ContentPage
from app.social.application.errors import ContentSyncError
from app.social.application.recent_import import RecentContentImport as ImportService
from app.social.application.recent_import_dtos import ImportPolicy
from app.social.import_models import RecentContentImport
from test_browser_connections_integration import BASIC, INSIGHTS, connect, setup
from test_creator_studio import script
from test_identity_integration import authenticate, signup
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_recent_import_integration import context, finish

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_0059_preserves_existing_notes_and_refuses_lossy_downgrade(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0058")
    issued = await signup(db)
    principal = await authenticate(db, issued)
    note_id = uuid4()
    async with db.sessions.begin() as session:
        await session.execute(
            text(
                "INSERT INTO studio_notes (id, creator_id, note, language, version) "
                "VALUES (:id, :creator, 'Preserve me', 'en', 1)"
            ),
            {"id": note_id, "creator": principal.creator.id},
        )
    with migration_url(db.url):
        command.upgrade(alembic_config(), "head")
    settings = get_settings().model_copy(update={"creator_studio_owner_id": issued.session.user_id})
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    studio = CreatorStudio(db.sessions)
    assert (await studio.detail(principal, note_id))["note"] == "Preserve me"
    await studio.delete_note(principal, note_id)
    with migration_url(db.url), pytest.raises(DBAPIError, match="export/restore"):
        command.downgrade(alembic_config(), "0058")
    async with db.sessions() as session:
        note = await session.get(StudioNote, note_id)
        assert note is not None and note.deleted_at is not None and note.note == "Preserve me"


async def test_catalog_selection_alone_authorizes_video_acquisition(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    connections, actor, vault, authorization, _, issued = await setup(db)
    connected = await connect(connections, actor, authorization)
    account = connected.social_account_id
    assert account is not None
    service = ImportService(
        vault,
        MockInstagramContentProvider(),
        SqlAlchemyRecentImportUnitOfWork(db.sessions),
        basic_scope=BASIC,
        insights_scope=INSIGHTS,
    )
    run = await service.start(actor.creator_id, account, catalog_only=True)
    assert run.import_id is not None
    await finish(service, run.import_id)
    principal = await authenticate(db, issued)
    settings = get_settings().model_copy(update={"creator_studio_owner_id": issued.session.user_id})
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    studio = CreatorStudio(db.sessions)
    catalog = await studio.reels(principal, account, limit=5, sort="views")
    assert catalog["catalog"]["history_complete"] and catalog["total_imported"] == 4
    assert catalog["downloaded"] == 0 and catalog["profiles"] == 0
    assert catalog["catalog"]["catalog_updated_at"] is not None
    assert catalog["catalog"]["metrics_updated_at"] is not None
    selected = UUID(catalog["items"][0]["content_id"])
    with pytest.raises(StudioUnavailable):
        await studio.reels(principal, uuid4(), limit=5)
    with pytest.raises(StudioUnavailable):
        await studio.analyze(principal, account, [selected, uuid4()])
    jobs = await studio.analyze(principal, account, [selected])
    assert (await studio.analyze(principal, account, [selected]))[0]["id"] == jobs[0]["id"]
    job = await studio.load_job(jobs[0]["id"])
    assert job is not None
    await studio.profile_input(job)
    async with db.sessions() as session:
        assets = {row.id: row for row in await session.scalars(select(ContentMediaAsset))}
        events = list(
            await session.scalars(
                select(OutboxEvent).where(OutboxEvent.event_type == "media.acquisition.requested")
            )
        )
        assert len(events) == 1
        assert assets[events[0].aggregate_id].content_item_id == selected
        assert await session.scalar(select(func.count()).select_from(StudioJob)) == 1


async def test_delete_restore_fences_generation_and_edit_without_changing_other_notes(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    issued = await signup(db)
    principal = await authenticate(db, issued)
    settings = get_settings().model_copy(update={"creator_studio_owner_id": issued.session.user_id})
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    service = CreatorStudio(db.sessions)
    note = await service.save_note(principal, SaveNote(note="Удаляемая заметка", language="ru"))
    other = await service.save_note(principal, SaveNote(note="Keep me", language="en"))
    command = Generate(command_id=uuid4(), version=1)
    started = await service.generate(principal, note["id"], command)
    job = await service.load_job(started["id"])
    assert job is not None
    await service.delete_note(principal, note["id"])
    await service.delete_note(principal, note["id"])  # idempotent
    with pytest.raises(StudioUnavailable):
        await service.detail(principal, note["id"])
    with pytest.raises(StudioUnavailable):
        await service.generate(principal, note["id"], command)
    await service.complete_script(job, script(), "a" * 64)
    history = await CreatorStudio(db.sessions).history(principal)  # reload
    assert [row["id"] for row in history["notes"]] == [other["id"]]
    assert [row["id"] for row in history["deleted_notes"]] == [note["id"]]
    assert not history["jobs"]
    restored = await service.delete_note(principal, note["id"], restore=True)
    await service.complete_script(job, script(), "a" * 64)  # late response after restore
    assert not (await service.detail(principal, note["id"]))["revisions"]
    new = await service.generate(
        principal, note["id"], Generate(command_id=uuid4(), version=restored["version"])
    )
    new_job = await service.load_job(new["id"])
    assert new_job is not None
    await service.complete_script(new_job, script(), "a" * 64)
    revision = (await service.detail(principal, note["id"]))["revisions"][0]
    edit = await service.generate(
        principal,
        note["id"],
        Generate(
            command_id=uuid4(),
            version=restored["version"],
            feedback="Shorter",
            parent_revision=revision["id"],
        ),
    )
    edit_job = await service.load_job(edit["id"])
    assert edit_job is not None
    # Both transactions serialize by owner: either commit-before-delete or cancel-before-commit.
    await asyncio.wait_for(
        asyncio.gather(
            service.delete_note(principal, note["id"]),
            service.complete_script(edit_job, script(), "a" * 64),
        ),
        5,
    )
    restored = await service.delete_note(principal, note["id"], restore=True)
    revisions = (await service.detail(principal, note["id"]))["revisions"]
    assert revisions[0] == revision and len(revisions) in (1, 2)
    assert (await service.detail(principal, other["id"]))["note"] == "Keep me"
    outsider = await authenticate(db, await signup(db, "outsider@example.com"))
    settings = settings.model_copy(update={"creator_studio_owner_id": outsider.principal.user.id})
    for restore in (True, False):
        with pytest.raises(StudioUnavailable):
            await service.delete_note(outsider, note["id"], restore=restore)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(StudioNote)) == 2
        assert await session.scalar(select(func.count()).select_from(ScriptRevision)) == len(
            revisions
        )
        row = await session.get(StudioJob, job.id)
        assert row is not None and row.state == "canceled" and row.finished_at is not None
        assert row.timings["queue_wait_seconds"] >= 0


async def test_catalog_pages_are_idempotent_and_download_no_video(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    creator, account, provider, build = await context(
        db, policy=ImportPolicy(max_items=50, max_pages=10, page_size=20)
    )
    sample = (
        await provider.list_content_page(
            "mock-provider-credential", "mock-account-pilot", cursor=None, page_size=5
        )
    ).items[0]
    cursors: list[str | None] = []

    async def page(
        access_token: str, provider_account_id: str, *, cursor: str | None, page_size: int | None
    ) -> ContentPage:
        cursors.append(cursor)
        start = int(cursor) if cursor else 0
        stop = min(start + (page_size or 5), 63)
        return ContentPage(
            items=tuple(
                replace(
                    sample,
                    provider_content_id=f"synthetic-{i}",
                    published_at=sample.fetched_at - timedelta(days=i + 1),
                    current_metrics=tuple(
                        replace(metric, metric_value=Decimal(1000 if i == 62 else i))
                        for metric in sample.current_metrics
                    ),
                    thumbnail_url="https://media.example.invalid/thumb.jpg",
                )
                for i in range(start, stop)
            ),
            next_cursor=str(stop) if stop < 63 else None,
        )

    monkeypatch.setattr(provider, "list_content_page", page)
    first, simultaneous = await asyncio.gather(
        *(build().start(creator, account, max_items=50, catalog_only=True) for _ in range(2))
    )
    assert first.import_id is not None and first.import_id == simultaneous.import_id
    await finish(build(), first.import_id)
    status = await build().status(creator, account)
    assert status.catalog_only and status.continuation_available and not status.history_complete
    assert status.queued_for_analysis == 0 and status.imported == 50
    more = await build().start(
        creator, account, max_items=20, catalog_only=True, continue_older=True
    )
    assert more.import_id is not None
    await finish(build(), more.import_id)
    assert "50" in cursors and (await build().status(creator, account)).history_complete
    ranked = await ReadPilotInsights(db.sessions).execute(creator, account, sort="views", limit=5)
    assert ranked[0].media_id == "synthetic-62"  # Oldest Reel, discovered beyond the first batch.
    repeated = await build().start(creator, account, max_items=50, catalog_only=True)
    assert repeated.import_id is not None
    await finish(build(), repeated.import_id)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == 63
        assets = {
            row.id: row.media_kind for row in await session.scalars(select(ContentMediaAsset))
        }
        events = list(
            await session.scalars(
                select(OutboxEvent).where(OutboxEvent.event_type == "media.acquisition.requested")
            )
        )
        assert events and all(
            assets[UUID(str(event.payload["asset_id"]))] == "image" for event in events
        )
        assert not await session.scalar(select(StudioJob.id).limit(1))
    with pytest.raises(ContentSyncError):
        await build().start(uuid4(), account, catalog_only=True)


async def test_rate_limit_preserves_metadata_and_blocks_early_refresh(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    creator, account, provider, build = await context(db)
    original = provider.list_content_page

    async def limited(
        access_token: str, provider_account_id: str, *, cursor: str | None, page_size: int | None
    ) -> ContentPage:
        return replace(
            await original(access_token, provider_account_id, cursor=cursor, page_size=page_size),
            rate_limited=True,
            retry_after=180,
        )

    monkeypatch.setattr(provider, "list_content_page", limited)
    run = await build().start(creator, account, catalog_only=True)
    assert run.import_id is not None
    await finish(build(), run.import_id)
    status = await build().status(creator, account)
    assert status.state == "partial" and status.error == "rate_limited" and status.imported > 0
    assert status.retry_at is not None and status.retry_at > datetime.now(UTC) + timedelta(
        seconds=170
    )
    with pytest.raises(ContentSyncError, match="rate_limited"):
        await build().start(creator, account, catalog_only=True)
    async with db.sessions.begin() as session:
        await session.execute(
            update(RecentContentImport).values(retry_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    assert (await build().start(creator, account, catalog_only=True)).import_id != run.import_id


async def test_ranking_uses_all_pages_and_preserves_missing_metrics(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    creator, account, _, build = await context(db)
    run = await build().start(creator, account, catalog_only=True)
    assert run.import_id is not None
    await finish(build(), run.import_id)
    reader = ReadPilotInsights(db.sessions)
    original = await reader.execute(creator, account)
    assert len(original) == 4
    ranked = await reader.execute(creator, account, sort="views")
    values = [
        Decimal(item.metrics["views"].value) for item in ranked if item.metrics["views"] is not None
    ]
    assert values == sorted(values, reverse=True)
    assert await reader.execute(uuid4(), account) == ()
    assert all(row.engagement_percent is None for row in ranked)
    assert all(row.views_7d is None for row in ranked)
    assert any(row.metrics["shares"] is None for row in ranked)
    # A real stored horizon observation is separate from the latest lifetime counter.
    async with db.sessions.begin() as session:
        metric = await session.scalar(
            select(MetricSnapshot).where(MetricSnapshot.metric_name == "views").limit(1)
        )
        assert metric is not None
        published = await session.scalar(
            select(ContentItem.published_at).where(ContentItem.id == metric.content_item_id)
        )
        assert published is not None
        session.add(
            MetricSnapshot(
                content_item_id=metric.content_item_id,
                provider_payload_id=metric.provider_payload_id,
                metric_name="views",
                metric_value=Decimal(7),
                observed_at=published + timedelta(days=7),
                fetched_at=datetime.now(UTC),
            )
        )
    horizons = await reader.execute(creator, account, sort="views_7d")
    assert horizons[0].views_7d == "7.000000"
    assert len(await reader.execute(creator, account, limit=2)) == 2
    assert [
        row.content_id for row in await reader.execute(creator, account, limit=2, offset=2)
    ] == [row.content_id for row in original[2:]]


async def test_refresh_status_preserves_success_clock_and_counts_stored_videos_once(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    connections, actor, vault, authorization, _, issued = await setup(db)
    connected = await connect(connections, actor, authorization)
    account = connected.social_account_id
    assert account is not None
    provider = MockInstagramContentProvider()
    service = ImportService(
        vault,
        provider,
        SqlAlchemyRecentImportUnitOfWork(db.sessions),
        basic_scope=BASIC,
        insights_scope=INSIGHTS,
    )
    principal = await authenticate(db, issued)
    settings = get_settings().model_copy(update={"creator_studio_owner_id": issued.session.user_id})
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    studio = CreatorStudio(db.sessions)
    initial = await studio.reels(principal, account)
    assert initial["catalog"]["catalog_updated_at"] is None
    run = await service.start(actor.creator_id, account, catalog_only=True)
    assert run.import_id is not None
    # Concurrent buttons/tabs coalesce to the same durable job.
    again = await service.start(actor.creator_id, account, catalog_only=True)
    assert again.import_id == run.import_id
    await finish(service, run.import_id)
    before = await studio.reels(principal, account)
    item_id = UUID(before["items"][0]["content_id"])
    original = provider.list_content_page

    async def unfinished_page(
        access_token: str, provider_account_id: str, *, cursor: str | None, page_size: int | None
    ) -> ContentPage:
        return replace(
            await original(access_token, provider_account_id, cursor=cursor, page_size=page_size),
            next_cursor="synthetic-next",
        )

    monkeypatch.setattr(provider, "list_content_page", unfinished_page)
    partial = await service.start(actor.creator_id, account, catalog_only=True)
    assert partial.import_id is not None
    progress = await service.page(partial.import_id, 0)
    assert progress.status.pages
    await service.fail(partial.import_id, "provider_unavailable")
    async with db.sessions.begin() as session:
        # Synthetic bytes are never fetched; count distinct publications, not assets.
        for i, kind in enumerate(("video", "video", "image")):
            session.add(
                ContentMediaAsset(
                    content_item_id=item_id,
                    media_kind=kind,
                    acquisition_state="stored",
                    storage_key=f"synthetic/{i}",
                    content_type="video/mp4" if kind == "video" else "image/jpeg",
                    byte_size=1,
                    sha256=str(i + 1) * 64,
                )
            )
    after = await studio.reels(principal, account, limit=5, sort="views", period="year")
    assert after["downloaded"] == 1 and after["profiles"] == 0
    assert after["catalog"]["state"] == "partial"
    assert after["catalog"]["catalog_updated_at"] == before["catalog"]["catalog_updated_at"]
    assert after["catalog"]["metrics_updated_at"] >= before["catalog"]["metrics_updated_at"]
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == 4
        assert not await session.scalar(select(StudioJob.id).limit(1))
