"""Additional depth, durable continuation and additive migration on disposable PostgreSQL."""

from dataclasses import replace

import pytest
from alembic import command
from sqlalchemy import func, select, update

from app.content.models import ContentItem, MetricSnapshot
from app.social.application.content_listing_dtos import ContentPage
from app.social.application.recent_import_dtos import ImportPolicy
from app.social.import_models import RecentContentImport
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_recent_import_integration import context, finish

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_depth_and_continuation_are_durable_idempotent_and_private(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    creator, account, provider, build = await context(
        db, policy=ImportPolicy(max_items=50, max_pages=10)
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
        assert access_token == "mock-provider-credential"
        cursors.append(cursor)
        start = int(cursor.split(":")[1]) if cursor else 0
        stop = min(start + (page_size or 5), 60)
        return ContentPage(
            items=tuple(
                replace(
                    sample,
                    provider_account_id=provider_account_id,
                    provider_content_id=f"depth-test-{index}",
                    caption=f"Synthetic Reel {index}",
                )
                for index in range(start, stop)
            ),
            next_cursor=f"private:{stop}" if stop < 60 else None,
        )

    monkeypatch.setattr(provider, "list_content_page", page)
    first = await build().start(creator, account, max_items=10)
    assert first.import_id is not None
    await finish(build(), first.import_id)
    assert (await build().status(creator, account)).continuation_available
    more = await build().start(creator, account, max_items=20, continue_older=True)
    assert more.import_id is not None
    await finish(build(), more.import_id)
    assert "private:10" in cursors
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == 30
    repeated = await build().start(creator, account, max_items=50)
    assert repeated.import_id is not None
    await finish(build(), repeated.import_id)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == 50
    assert "private:" not in str(await build().status(creator, account))


async def test_0058_preserves_existing_imports_and_metric_history(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator, account, _, build = await context(db)
    first = await build().start(creator, account)
    assert first.import_id is not None
    await finish(build(), first.import_id)
    # This is a pre-0058 fixture, before 0060 started recording checkpoints.
    # A modern checkpoint must still refuse downgrade (covered by the 0060 suite).
    async with db.sessions.begin() as session:
        await session.execute(
            update(RecentContentImport).values(oldest_found_at=None, checkpoint_at=None)
        )
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0057")
    async with db.sessions() as session:
        before_content = [
            (row.id, row.caption)
            for row in await session.scalars(select(ContentItem).order_by(ContentItem.id))
        ]
        before_metrics = [
            (row.id, row.metric_value, row.observed_at)
            for row in await session.scalars(select(MetricSnapshot).order_by(MetricSnapshot.id))
        ]
    with migration_url(db.url):
        command.upgrade(alembic_config(), "head")
    async with db.sessions() as session:
        assert before_content == [
            (row.id, row.caption)
            for row in await session.scalars(select(ContentItem).order_by(ContentItem.id))
        ]
        assert before_metrics == [
            (row.id, row.metric_value, row.observed_at)
            for row in await session.scalars(select(MetricSnapshot).order_by(MetricSnapshot.id))
        ]
