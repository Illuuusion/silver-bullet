"""Explicit owner operator commands; no automatic startup, shared outbox or live probe.

worker: serve only the trends queue; enqueue: persist a dedicated intent then dispatch;
dispatch: recover committed intents after a launch failure; purge: DB deletion only.
Run enqueue every two hours after owner permission; search cache lasts six hours.
"""

import argparse
import asyncio
import hashlib
import json
from contextlib import suppress
from datetime import UTC, datetime

from sqlalchemy import text
from temporalio import activity
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.worker import Worker

from app.config import get_settings
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.trends import SqlTrendStore
from app.infrastructure.trend_providers import youtube_provider
from app.workflows.trends import YouTubeTrendsWorkflow

QUEUE = "youtube-trends-metadata"


@activity.defn(name="collect_youtube_trends")
async def collect(payload: dict[str, str]) -> str:
    return await youtube_provider().collect(
        datetime.now(UTC),
        profiles=tuple(int(value) for value in payload["profiles"].split(",")),
        language=payload["language"],
        region=payload["region"],
        max_pages=int(payload["pages"]),
    )


async def dispatch(client: Client) -> None:
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                text("""SELECT id,payload FROM trend_collection_intents
            WHERE NOT dispatched ORDER BY created_at LIMIT 20""")
            )
        ).all()
    for identity, payload in rows:
        with suppress(WorkflowAlreadyStartedError):
            await client.start_workflow(
                YouTubeTrendsWorkflow.run,
                payload,
                id=identity,
                task_queue=QUEUE,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            )
        async with SessionLocal.begin() as session:
            await session.execute(
                text("""UPDATE trend_collection_intents
                SET dispatched=true WHERE id=:id"""),
                {"id": identity},
            )


async def run(args: argparse.Namespace) -> None:
    now = datetime.now(UTC)
    settings = get_settings()
    if args.action == "purge":
        await SqlTrendStore(SessionLocal).purge(now)
        print("Expired public trends deleted")
        return
    if settings.read_only_enabled or not youtube_provider().available:
        raise SystemExit(
            "YouTube collection disabled: owner enablement, policy readiness and key required"
        )
    if args.action == "enqueue":
        payload = {
            "at": now.isoformat(),
            "profiles": args.profiles,
            "language": args.language,
            "region": args.region,
            "pages": str(args.pages),
        }
        # Stable operation id per two-hour tick and explicit collection profile.
        digest = hashlib.sha256(
            json.dumps(
                {**payload, "at": str(int(now.timestamp()) // 7200)}, sort_keys=True
            ).encode()
        ).hexdigest()[:32]
        async with SessionLocal.begin() as session:
            await session.execute(
                text("""INSERT INTO trend_collection_intents(id,payload)
                VALUES (:id,CAST(:payload AS jsonb)) ON CONFLICT(id) DO NOTHING"""),
                {
                    "id": f"youtube-trends-{digest}",
                    "payload": json.dumps(payload),
                },
            )
    client = await Client.connect(settings.temporal_target, namespace=settings.temporal_namespace)
    if args.action == "worker":
        async with Worker(
            client,
            task_queue=QUEUE,
            workflows=[YouTubeTrendsWorkflow],
            activities=[collect],
            max_concurrent_activities=1,
        ):
            await asyncio.Event().wait()
    else:
        await dispatch(client)
        print("Committed trends intents dispatched; no media jobs used")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("worker", "enqueue", "dispatch", "purge"))
    parser.add_argument("--profiles", default="0,1,2,3,4,5,6,7,8,9")
    parser.add_argument("--language", choices=("ru", "en"), default="en")
    parser.add_argument("--region", default="US")
    parser.add_argument("--pages", type=int, choices=(1, 2), default=1)
    args = parser.parse_args()
    try:
        await run(args)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
