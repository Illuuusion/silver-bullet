"""Real PostgreSQL proof of ownership, boundedness, append-only metrics and recovery."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update

from app.analytics.metric_horizons import (
    MetricHorizon,
    MetricSnapshotObservation,
    select_metric_horizon,
)
from app.content.models import ContentItem, ContentMediaAsset, MetricSnapshot
from app.infrastructure.persistence.recent_imports import SqlAlchemyRecentImportUnitOfWork
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.platforms.instagram.mock_content import MockInstagramContentProvider
from app.social.application.connection_dtos import ProviderIdentity
from app.social.application.content_listing_dtos import ContentPage
from app.social.application.errors import ContentSyncError, OAuthProviderError
from app.social.application.recent_import import RecentContentImport
from app.social.application.recent_import_dtos import ImportPolicy
from app.social.import_models import RecentContentImport as ImportRow
from app.social.models import SocialConnection, SocialConnectionStatus
from test_browser_connections_integration import BASIC, INSIGHTS, connect, setup
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
NOW = datetime(2026, 10, 1, 12, tzinfo=UTC)
DEFAULT_POLICY = ImportPolicy()


async def context(
    db: MigrationDatabase, *, fault: str | None = None, policy: ImportPolicy = DEFAULT_POLICY
):
    connections, actor, vault, authorization, _, _ = await setup(
        db,
        subject="mock-account-pilot",
        principal=ProviderIdentity(subject_id="mock-principal-pilot", issuer="mock-instagram-app"),
    )
    connected = await connect(connections, actor, authorization)
    assert connected.social_account_id is not None
    provider = MockInstagramContentProvider(observed_at=NOW, fault=fault)

    def service() -> RecentContentImport:
        return RecentContentImport(
            vault,
            provider,
            SqlAlchemyRecentImportUnitOfWork(db.sessions),
            basic_scope=BASIC,
            insights_scope=INSIGHTS,
            policy=policy,
        )

    return actor.creator_id, connected.social_account_id, provider, service


async def finish(service: RecentContentImport, import_id: UUID) -> None:
    for page in range(10):
        progress = await service.page(import_id, page)
        if progress.status.state != "importing":
            return
    pytest.fail("Import did not stop")


async def test_repeat_concurrent_requests_page_retries_and_horizons(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator, account, provider, build = await context(db)
    starts = await asyncio.gather(*(build().start(creator, account) for _ in range(2)))
    assert starts[0].import_id == starts[1].import_id
    run = starts[0].import_id
    assert run is not None
    pages = await asyncio.gather(*(build().page(run, 0) for _ in range(2)))
    assert pages[0].status == pages[1].status
    await finish(build(), run)
    status = await build().status(creator, account)
    assert (status.state, status.pages, status.discovered, status.imported, status.skipped) == (
        "completed",
        2,
        7,
        4,
        3,
    )
    assert status.created == status.queued_for_analysis == 4
    async with db.sessions() as session:
        items = list((await session.scalars(select(ContentItem))).all())
        timestamps = {item.id: item.published_at for item in items}
        assert await session.scalar(select(func.count()).select_from(ContentMediaAsset)) == 4
        assert await session.scalar(select(func.count()).select_from(MetricSnapshot)) == 11
        assert await session.scalar(select(func.count()).select_from(ImportRow)) == 1
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.event_type == "media.acquisition.requested")
            )
            == 4
        )
        metrics = (await session.scalars(select(MetricSnapshot))).all()
        for item in items:
            observations = tuple(
                MetricSnapshotObservation(
                    id=m.id,
                    content_item_id=m.content_item_id,
                    metric_name=m.metric_name,
                    metric_value=m.metric_value,
                    observed_at=m.observed_at,
                )
                for m in metrics
            )
            for horizon in MetricHorizon:
                assert (
                    select_metric_horizon(
                        content_item_id=item.id,
                        published_at=item.published_at,
                        metric_name="views",
                        horizon=horizon,
                        observations=observations,
                    )
                    is None
                )
        sparse = next(item for item in items if item.external_content_id.endswith("sparse"))
        assert not any(
            m.content_item_id == sparse.id and m.metric_name == "shares" for m in metrics
        )
        assert all(m.observed_at == NOW and m.provider_payload_id is not None for m in metrics)
    # Same observed-at event deduplicates; a fresh observation appends.
    repeated = await build().start(creator, account)
    assert repeated.import_id is not None
    await finish(build(), repeated.import_id)
    assert (await build().status(creator, account)).created == 0
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(MetricSnapshot)) == 11
    provider.observed_at, provider.revision = NOW + timedelta(hours=1), 7
    changed = await build().start(creator, account)
    assert changed.import_id is not None
    await finish(build(), changed.import_id)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == 4
        assert await session.scalar(select(func.count()).select_from(ContentMediaAsset)) == 4
        assert await session.scalar(select(func.count()).select_from(MetricSnapshot)) == 22
        assert {
            item.id: item.published_at
            for item in (await session.scalars(select(ContentItem))).all()
        } == timestamps
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.event_type == "media.acquisition.requested")
            )
            == 4
        )


@pytest.mark.parametrize("fault", ["repeated_cursor", "transient"])
async def test_partial_progress_is_durable(
    isolated_migration_db: MigrationDatabase, fault: str
) -> None:
    creator, account, _, build = await context(isolated_migration_db, fault=fault)
    status = await build().start(creator, account)
    assert status.import_id is not None
    await build().page(status.import_id, 0)
    if fault == "transient":
        with pytest.raises(OAuthProviderError):
            await build().page(status.import_id, 1)
        await build().fail(status.import_id, "temporarily_unavailable")
    else:
        await build().page(status.import_id, 1)
    status = await build().status(creator, account)
    assert status.state == "partial" and status.imported > 0 and status.error
    async with isolated_migration_db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == status.created


async def test_ownership_eligibility_and_generation_fence(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator, account, provider, build = await context(db)
    with pytest.raises(ContentSyncError):
        await build().start(uuid4(), account)
    run = await build().start(creator, account)
    assert run.import_id is not None
    original = provider.list_content_page

    async def replace_authorization(
        access_token: str, provider_account_id: str, *, cursor: str | None, page_size: int | None
    ) -> ContentPage:
        page = await original(access_token, provider_account_id, cursor=cursor, page_size=page_size)
        async with db.sessions.begin() as session:
            await session.execute(update(SocialConnection).values(authorization_generation=2))
        return page

    provider.list_content_page = replace_authorization
    with pytest.raises(ContentSyncError):
        await build().page(run.import_id, 0)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == 0
    await build().fail(run.import_id, "authorization_required")
    for state in (SocialConnectionStatus.DISCONNECTED, SocialConnectionStatus.EXPIRED):
        async with db.sessions.begin() as session:
            await session.execute(update(SocialConnection).values(status=state))
        with pytest.raises(ContentSyncError):
            await build().start(creator, account)


async def test_insights_missing_still_imports_content(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator, account, _, build = await context(db, policy=ImportPolicy(max_items=2))
    async with db.sessions.begin() as session:
        await session.execute(update(SocialConnection).values(granted_scopes=[BASIC]))
    status = await build().start(creator, account)
    assert status.import_id is not None and not status.metrics_available
    await finish(build(), status.import_id)
    assert (await build().status(creator, account)).imported == 2
    async with db.sessions() as session:
        names = list(await session.scalars(select(MetricSnapshot.metric_name)))
        assert names == ["likes", "likes"]
        assert not set(names) & {"views", "reach", "shares", "saves"}


async def test_metadata_update_permalink_collision_and_timestamp_preservation(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from dataclasses import replace

    db = isolated_migration_db
    creator, account, provider, build = await context(db)
    first = await build().start(creator, account)
    assert first.import_id is not None
    await finish(build(), first.import_id)
    original = provider.list_content_page

    async def changed(
        access_token: str, provider_account_id: str, *, cursor: str | None, page_size: int | None
    ) -> ContentPage:
        page = await original(access_token, provider_account_id, cursor=cursor, page_size=page_size)
        items = list(page.items)
        if cursor is None:
            items[0] = replace(
                items[0], caption="Updated caption", published_at=NOW - timedelta(days=15)
            )
            items[3] = replace(
                items[0], provider_content_id="mock-media-distinct-id-same-permalink"
            )
        return replace(page, items=tuple(items))

    provider.list_content_page = changed
    repeated = await build().start(creator, account)
    assert repeated.import_id is not None
    await finish(build(), repeated.import_id)
    async with db.sessions() as session:
        items = (await session.scalars(select(ContentItem))).all()
        assert len(items) == 5
        matches = [item for item in items if item.caption == "Updated caption"]
        assert len(matches) == 2 and matches[0].permalink == matches[1].permalink
        existing = next(item for item in matches if item.external_content_id.endswith("recent"))
        assert existing.published_at == datetime(2026, 9, 30, 7, tzinfo=UTC)


async def test_page_is_atomic_and_outbox_requires_commit(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from dataclasses import replace

    db = isolated_migration_db
    creator, account, provider, build = await context(db)
    async with SqlAlchemyRecentImportUnitOfWork(db.sessions) as uow:
        connection = await uow.connections.find_active_by_social_account(
            creator, "instagram", account
        )
        assert connection is not None
        await uow.create_import(
            creator,
            account,
            connection.id,
            connection.authorization_generation,
            True,
            ImportPolicy(),
        )
        async with db.sessions() as observer:
            assert await observer.scalar(select(func.count()).select_from(OutboxEvent)) == 0
        await uow.rollback()
    started = await build().start(creator, account)
    assert started.import_id is not None
    original = provider.list_content_page

    async def wrong_owner(
        access_token: str, provider_account_id: str, *, cursor: str | None, page_size: int | None
    ) -> ContentPage:
        page = await original(access_token, provider_account_id, cursor=cursor, page_size=page_size)
        return replace(
            page,
            items=page.items[:1] + (replace(page.items[1], provider_account_id="foreign-account"),),
        )

    provider.list_content_page = wrong_owner
    with pytest.raises(ContentSyncError):
        await build().page(started.import_id, 0)
    async with db.sessions() as session:
        for model in (ContentItem, ContentMediaAsset, MetricSnapshot):
            assert await session.scalar(select(func.count()).select_from(model)) == 0
        assert await session.scalar(select(func.count()).select_from(OutboxEvent)) == 1
    assert (await build().status(creator, account)).pages == 0


async def test_wrong_platform_and_unverified_expired_connections_are_rejected(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from dataclasses import replace

    db = isolated_migration_db
    creator, account, provider, build = await context(db)
    started = await build().start(creator, account)
    assert started.import_id is not None
    original = provider.list_content_page

    async def wrong_platform(
        access_token: str, provider_account_id: str, *, cursor: str | None, page_size: int | None
    ) -> ContentPage:
        page = await original(access_token, provider_account_id, cursor=cursor, page_size=page_size)
        return replace(page, items=(replace(page.items[0], provider="unsupported-platform"),))

    provider.list_content_page = wrong_platform
    with pytest.raises(ContentSyncError):
        await build().page(started.import_id, 0)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == 0
    await build().fail(started.import_id, "authorization_required")
    async with db.sessions.begin() as session:
        await session.execute(
            update(SocialConnection).values(
                access_token_expires_at=datetime(2000, 1, 1, tzinfo=UTC)
            )
        )
    with pytest.raises(ContentSyncError):
        await build().start(creator, account)
    async with db.sessions.begin() as session:
        await session.execute(
            update(SocialConnection).values(access_token_expires_at=None, provider_issuer=None)
        )
    with pytest.raises(ContentSyncError):
        await build().start(creator, account)


async def test_interrupted_run_can_be_explicitly_restarted_and_old_page_cannot_write(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator, account, _, build = await context(db)
    started = await build().start(creator, account)
    assert started.import_id is not None
    saved = await build().page(started.import_id, 0)
    assert saved.status.imported > 0
    async with db.sessions.begin() as session:
        await session.execute(
            update(ImportRow)
            .where(ImportRow.id == started.import_id)
            .values(updated_at=datetime.now(UTC) - timedelta(minutes=31))
        )
    status = await build().status(creator, account)
    assert status.state == "importing" and status.recovery_available
    # Status is read-only: only this explicit POST use case closes the old run.
    restarted = await build().start(creator, account)
    assert restarted.import_id is not None and restarted.import_id != started.import_id
    old = await build().page(started.import_id, 1)
    assert old.status.state == "partial" and old.status.error == "interrupted"
    await finish(build(), restarted.import_id)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == 4
