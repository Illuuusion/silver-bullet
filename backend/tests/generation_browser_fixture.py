"""Loopback-only synthetic browser fixture. Never load pilot config or owner data."""

import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import uvicorn
from alembic import command
from sqlalchemy import select, update
from sqlalchemy.engine import make_url
from temporalio.client import Client
from temporalio.worker import Worker

from app.config import Settings, get_settings

Settings.model_config["env_file"] = None

from app.creators.models import Creator  # noqa: E402
from app.infrastructure.database import SessionLocal, engine  # noqa: E402
from app.infrastructure.persistence.creator_studio import CreatorStudio  # noqa: E402
from app.infrastructure.temporal import TemporalContentPageSyncLauncher  # noqa: E402
from app.main import app  # noqa: E402
from app.social.models import SocialAccount, SocialConnection  # noqa: E402
from app.workflows.creator_studio import CreatorStudioWorkflow  # noqa: E402
from app.workflows.creator_studio_activities import StudioActivities, StudioLauncher  # noqa: E402
from app.workflows.outbox import ContentPageSyncOutboxDispatcher  # noqa: E402
from test_identity_integration import signup  # noqa: E402
from test_media_analysis_artifacts_integration import (  # noqa: E402
    MigrationDatabase,
    alembic_config,
)


async def main() -> None:
    url = make_url(get_settings().database_url)
    if url.host != "127.0.0.1" or url.port != 58432 or url.database != "ai_generation_disposable":
        raise ValueError("Only the named disposable loopback database is allowed")
    db = MigrationDatabase(str(get_settings().database_url), SessionLocal, engine)
    issued = await signup(db, f"browser-{uuid4()}@example.invalid")
    account = uuid4()
    async with SessionLocal.begin() as session:
        await session.execute(
            update(Creator)
            .where(Creator.owner_user_id == issued.session.user_id)
            .values(
                preferred_language="ru",
                onboarding_completed_at=datetime.now(UTC),
            )
        )
        creator = await session.scalar(
            select(Creator).where(Creator.owner_user_id == issued.session.user_id)
        )
        assert creator
        session.add(
            SocialAccount(
                id=account,
                creator_id=creator.id,
                platform="instagram",
                external_account_id=str(account),
                handle="synthetic_browser",
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
        )
        await session.flush()
        session.add(
            SocialConnection(
                creator_id=creator.id,
                provider="instagram",
                social_account_id=account,
                status="disconnected",
                granted_scopes=[],
            )
        )
    os.environ["APP_CREATOR_STUDIO_OWNER_ID"] = str(issued.session.user_id)
    os.environ["APP_CREATOR_STUDIO_ENABLED"] = "true"
    get_settings.cache_clear()
    receipt = Path("/tmp/sb-generation-browser-session.json")
    receipt.write_text(json.dumps({"secret": issued.secret, "account": str(account)}))
    receipt.chmod(0o600)
    client = await Client.connect("127.0.0.1:7233")
    queue = f"synthetic-browser-{uuid4()}"
    activities = StudioActivities(CreatorStudio())
    dispatcher = ContentPageSyncOutboxDispatcher(
        TemporalContentPageSyncLauncher(client),
        studio_launcher=StudioLauncher(client, queue),
    )

    async def dispatch() -> None:
        while True:
            await dispatcher.dispatch_once()
            await asyncio.sleep(0.2)

    async with Worker(
        client,
        task_queue=queue,
        workflows=[CreatorStudioWorkflow],
        activities=[activities.execute, activities.fail],
        max_concurrent_activities=1,
    ):
        task = asyncio.create_task(dispatch())
        try:
            await uvicorn.Server(
                uvicorn.Config(
                    app, host="127.0.0.1", port=18121, log_level="warning", access_log=False
                )
            ).serve()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await engine.dispose()


if __name__ == "__main__":
    url = make_url(get_settings().database_url)
    if url.host != "127.0.0.1" or url.port != 58432 or url.database != "ai_generation_disposable":
        raise ValueError("Only the named disposable loopback database is allowed")
    command.upgrade(alembic_config(), "head")
    asyncio.run(main())
