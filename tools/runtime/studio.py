"""Run existing Studio workflows only for fresh, explicitly submitted script jobs.

The full outbox dispatcher/reconciler and media workers must stay stopped. The
SQL eligibility fence runs before claim, so legacy held intents remain untouched.
"""

import asyncio
import os
from contextlib import AsyncExitStack
from datetime import datetime

from app.config import get_settings
from app.infrastructure.database import close_database
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.persistence.studio_models import StudioJob
from app.infrastructure.recent_import_runtime import build_recent_import
from app.infrastructure.temporal import (
    TemporalContentPageSyncLauncher,
    TemporalRecentImportLauncher,
    get_temporal_client,
)
from app.operations.team_catalog import fresh_catalog_events
from app.workflows.creator_studio import CreatorStudioWorkflow
from app.workflows.creator_studio_activities import StudioActivities, StudioLauncher
from app.workflows.outbox import ContentPageSyncOutboxDispatcher, run_dispatcher
from app.workflows.recent_import import RecentContentImportWorkflow
from app.workflows.recent_import_activities import RecentImportActivities
from sqlalchemy import and_, or_, select
from sqlalchemy.engine import make_url
from temporalio.worker import Worker


async def main() -> None:
    settings = get_settings()
    if settings.environment != "closed-pilot" or not settings.creator_studio_enabled:
        raise ValueError("Explicit closed Studio runtime required")
    not_before = datetime.fromisoformat(os.environ["SB_RUNTIME_NOT_BEFORE"])
    if not_before.tzinfo is None:
        raise ValueError("Timezone-aware runtime boundary required")
    queue = os.environ["SB_RUNTIME_STUDIO_QUEUE"]
    if not queue.startswith("sb-full-"):
        raise ValueError("Dedicated runtime queue required")
    team = settings.closed_team_test_enabled
    catalog_not_before = not_before
    if team:
        catalog_not_before = datetime.fromisoformat(
            os.environ["SB_RUNTIME_CATALOG_NOT_BEFORE"]
        )
        if catalog_not_before.tzinfo is None:
            raise ValueError("Timezone-aware catalog boundary required")
        database = make_url(settings.database_url)
        if (
            (database.host, database.port, database.database, database.username)
            != ("127.0.0.1", 58489, "sb_team_test", "sb_team_test")
            or settings.temporal_namespace != "sb-team-test-20261109"
            or settings.creator_processing_enabled
        ):
            raise ValueError(
                "Team catalog requires its isolated database and disabled media"
            )
    client = await get_temporal_client()
    activities = StudioActivities()
    eligible_jobs = select(StudioJob.id).where(
        StudioJob.kind == "script",
        StudioJob.created_at >= not_before,
    )
    if not settings.creator_studio_multi_user_enabled:
        eligible_jobs = eligible_jobs.where(
            StudioJob.user_id == settings.creator_studio_owner_id
        )
    scripts = and_(
        OutboxEvent.event_type == "studio.job.requested",
        OutboxEvent.aggregate_id.in_(eligible_jobs),
        OutboxEvent.created_at >= not_before,
    )
    catalog = fresh_catalog_events(catalog_not_before)
    import_queue = queue + "-catalog"
    dispatcher = ContentPageSyncOutboxDispatcher(
        TemporalContentPageSyncLauncher(client),
        studio_launcher=StudioLauncher(client, queue),
        recent_import_launcher=TemporalRecentImportLauncher(client, import_queue)
        if team
        else None,
        eligibility=lambda _now: or_(scripts, catalog) if team else scripts,
    )
    try:
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(
                Worker(
                    client,
                    task_queue=queue,
                    workflows=[CreatorStudioWorkflow],
                    activities=[activities.execute, activities.fail],
                    max_concurrent_activities=1,
                )
            )
            if team:
                catalog_activities = RecentImportActivities(build_recent_import)
                await stack.enter_async_context(
                    Worker(
                        client,
                        task_queue=import_queue,
                        workflows=[RecentContentImportWorkflow],
                        activities=[
                            catalog_activities.page,
                            catalog_activities.fail,
                            catalog_activities.checkpoint,
                        ],
                        max_concurrent_activities=1,
                    )
                )
            await run_dispatcher(dispatcher)
    finally:
        await close_database()


if __name__ == "__main__":
    asyncio.run(main())
