"""Actual link outbox -> Temporal collector; no provider call or historical reconstruction."""

import asyncio
from datetime import UTC, datetime, timedelta
from os import environ
from uuid import uuid4

import pytest
from temporalio import activity
from temporalio.client import Client
from temporalio.worker import Worker

from app.decision.decision import DecisionStatus
from app.infrastructure.persistence.creator_drafts import CreatorDrafts
from app.infrastructure.temporal import TemporalMetricHorizonLauncher
from app.workflows.metric_horizon_collection import (
    COLLECT_METRIC_HORIZON_ACTIVITY,
    GET_METRIC_HORIZON_CONTENT_ACTIVITY,
    CollectMetricHorizonActivityInput,
    CollectMetricHorizonActivityResult,
    MetricHorizonCollectionWorkflow,
    MetricHorizonCollectionWorkflowInput,
    MetricHorizonCollectionWorkflowResult,
    MetricHorizonContentActivityResult,
    metric_horizon_collection_workflow_id,
)
from app.workflows.outbox import ContentPageSyncOutboxDispatcher
from test_decision_outcome_integration import (
    _seed as seed_decision,  # pyright: ignore[reportPrivateUsage]
)
from test_draft_publication_integration import imported, request
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db


@pytest.mark.temporal_integration
@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("age", [timedelta(days=9), timedelta(hours=30)])
async def test_link_dispatch_retains_existing_horizon_schedule(
    isolated_migration_db: MigrationDatabase,
    age: timedelta,
) -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("set RUN_TEMPORAL_INTEGRATION=1 for real Temporal")
    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    drafts = CreatorDrafts(db.sessions)
    brief = await drafts.use(creator, account, decision)
    content = await imported(db, account, age)
    linked = await drafts.link(
        creator, account, brief.id, await request(drafts, creator, account, brief.id, content)
    )
    assert linked.publication
    published_at = linked.publication.published_at
    attempts: list[CollectMetricHorizonActivityInput] = []

    @activity.defn(name=GET_METRIC_HORIZON_CONTENT_ACTIVITY)
    async def get_content(
        data: MetricHorizonCollectionWorkflowInput,
    ) -> MetricHorizonContentActivityResult:
        assert data.creator_id == creator and data.content_item_id == content
        return MetricHorizonContentActivityResult(published_at=published_at)

    @activity.defn(name=COLLECT_METRIC_HORIZON_ACTIVITY)
    async def collect(
        data: CollectMetricHorizonActivityInput,
    ) -> CollectMetricHorizonActivityResult:
        attempts.append(data)
        return CollectMetricHorizonActivityResult(attempted=True, metrics_persisted=0)

    class PageLauncher:
        async def start(self, data: object) -> str:
            raise AssertionError("no import is authorized")

    client = await Client.connect("localhost:7233")
    queue = f"draft-publication-test-{uuid4()}"
    launcher = TemporalMetricHorizonLauncher(client, queue)
    data = MetricHorizonCollectionWorkflowInput(creator_id=creator, content_item_id=content)
    handle = client.get_workflow_handle(
        metric_horizon_collection_workflow_id(data),
        result_type=MetricHorizonCollectionWorkflowResult,
    )
    async with Worker(
        client,
        task_queue=queue,
        workflows=[MetricHorizonCollectionWorkflow],
        activities=[get_content, collect],
    ):
        dispatcher = ContentPageSyncOutboxDispatcher(
            PageLauncher(),
            metric_horizon_launcher=launcher,
            session_factory=db.sessions,
            aggregate_id=content,
        )
        assert await dispatcher.dispatch_once()
        try:
            if age.days == 9:
                result = await asyncio.wait_for(handle.result(), 10)
                assert result.attempted_horizons == () and result.metrics_persisted == 0
            else:

                async def wait_for_timer():
                    while True:
                        history = await handle.fetch_history()
                        timers = [
                            event.timer_started_event_attributes
                            for event in history.events
                            if event.HasField("timer_started_event_attributes")
                        ]
                        if timers:
                            return timers[0]
                        await asyncio.sleep(0.05)

                timer = await asyncio.wait_for(wait_for_timer(), 10)
                # Missed 24h is skipped; next checkpoint stays publication + 72h.
                expected = published_at + timedelta(hours=72) - datetime.now(UTC)
                assert abs(timer.start_to_fire_timeout.ToTimedelta() - expected) < timedelta(
                    seconds=5
                )
            assert attempts == []
            # Real duplicate delivery after running/completion converges to the same workflow.
            assert await launcher.start(data) is None
        finally:
            if age.days != 9:
                await handle.terminate(reason="isolated test cleanup")
