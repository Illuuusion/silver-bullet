"""Real transaction regression: a delayed provider response loses to authorization changes."""

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from app.content.models import ContentItem, MetricSnapshot
from app.infrastructure.persistence.social_content import SqlAlchemyIngestionUnitOfWork
from app.social.application.errors import ContentSyncError
from app.social.application.metrics import SyncContentMetrics
from app.social.application.metrics_dtos import ContentMetricsResult, SyncContentMetricsInput
from test_browser_connections_integration import connect, setup
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_metrics_application import FakeMetricsProvider, metrics_result

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("change", ["reconnect", "disconnect"])
async def test_metrics_write_is_fenced_after_concurrent_authorization_change(
    isolated_migration_db: MigrationDatabase, change: str
) -> None:
    db = isolated_migration_db
    connections, actor, vault, authorization, persistence, _ = await setup(db)
    connected = await connect(connections, actor, authorization)
    assert connected.social_account_id and connected.connection_id
    async with db.sessions.begin() as session:
        item = ContentItem(
            social_account_id=connected.social_account_id,
            platform="instagram",
            external_content_id="metric-race",
            kind="short_video",
            raw_payload={},
            fetched_at=datetime.now(UTC),
        )
        session.add(item)
        await session.flush()
        content_id = item.id
    started, release = asyncio.Event(), asyncio.Event()

    class Provider(FakeMetricsProvider):
        async def get_content_metrics(
            self, access_token: str, provider_content_id: str
        ) -> ContentMetricsResult:
            started.set()
            await release.wait()
            return metrics_result()

    service = SyncContentMetrics(
        vault, Provider(metrics_result()), SqlAlchemyIngestionUnitOfWork(db.sessions)
    )
    pending = asyncio.create_task(
        service.execute(
            SyncContentMetricsInput(creator_id=actor.creator_id, content_item_id=content_id)
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        if change == "reconnect":
            await connect(connections, actor, authorization)
        else:
            await persistence.disconnect(actor, "instagram", connected.connection_id)
        release.set()
        with pytest.raises(ContentSyncError):
            await asyncio.wait_for(pending, 5)
        async with db.sessions() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(MetricSnapshot)
                    .where(MetricSnapshot.content_item_id == content_id)
                )
                == 0
            )
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
