"""Disposable hard-kill worker; never reads dotenv or dispatches existing outbox."""

import asyncio
import os
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url
from temporalio.client import Client
from temporalio.worker import Worker

from app.config import Settings

Settings.model_config["env_file"] = None

from app.infrastructure.ollama_studio import OllamaStudio  # noqa: E402
from app.workflows.creator_studio import CreatorStudioWorkflow  # noqa: E402
from app.workflows.creator_studio_activities import StudioActivities  # noqa: E402


async def main() -> None:
    url = make_url(os.environ["APP_DATABASE_URL"])
    if (
        url.host != "127.0.0.1"
        or url.port != 58432
        or not (url.database or "").startswith("stage85a_")
    ):
        raise RuntimeError("Disposable database required")

    class Capture(OllamaStudio):
        async def _read(
            self, client: Any, method: str, path: str, body: bytes | None = None
        ) -> bytes:
            if path == "/api/chat":
                Path(os.environ["QUALITY_INFERENCE_MARKER"]).write_text("request_started")
            return await super()._read(client, method, path, body)

    activities = StudioActivities(model=Capture("http://127.0.0.1:11434"))
    async with Worker(
        await Client.connect("127.0.0.1:7233"),
        task_queue=os.environ["QUALITY_TASK_QUEUE"],
        workflows=[CreatorStudioWorkflow],
        activities=[activities.execute, activities.fail],
        max_concurrent_activities=1,
    ):
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
