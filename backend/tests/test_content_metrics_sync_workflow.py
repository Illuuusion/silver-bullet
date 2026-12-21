from datetime import timedelta
from os import environ
from uuid import UUID, uuid4

import pytest
from temporalio import activity
from temporalio.client import Client
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

from app.workflows.content_metrics_sync import (
    SELECT_CONTENT_METRICS_ACTIVITY,
    SYNC_CONTENT_METRICS_ACTIVITY,
    SyncContentMetricsActivityInput,
    SyncContentMetricsActivityResult,
    SyncSocialAccountContentMetricsWorkflow,
    SyncSocialAccountContentMetricsWorkflowInput,
    SyncSocialAccountContentMetricsWorkflowResult,
)
from app.workflows.content_page_sync import CONTENT_INGESTION_TASK_QUEUE

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
ACCOUNT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")


class Activities:
    def __init__(self, ids: list[UUID], fail: UUID | None = None) -> None:
        self.ids, self.fail, self.calls = ids, fail, list[UUID]()

    @activity.defn(name=SELECT_CONTENT_METRICS_ACTIVITY)
    async def select(self, _: SyncSocialAccountContentMetricsWorkflowInput) -> list[UUID]:
        return self.ids

    @activity.defn(name=SYNC_CONTENT_METRICS_ACTIVITY)
    async def sync(self, data: SyncContentMetricsActivityInput) -> SyncContentMetricsActivityResult:
        self.calls.append(data.content_item_id)
        if data.content_item_id == self.fail:
            raise ApplicationError(
                "unsupported", type="MetricsSyncPermanentError", non_retryable=True
            )
        return SyncContentMetricsActivityResult(
            content_item_id=data.content_item_id, metrics_persisted=2
        )


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_metrics_workflow_aggregates_partial_success_against_temporal() -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("set RUN_TEMPORAL_INTEGRATION=1")
    ids = [uuid4(), uuid4(), uuid4()]
    activities = Activities(ids, ids[1])
    client = await Client.connect("localhost:7233", namespace="default")
    queue = f"{CONTENT_INGESTION_TASK_QUEUE}-metrics-test-{uuid4()}"
    async with Worker(
        client,
        task_queue=queue,
        workflows=[SyncSocialAccountContentMetricsWorkflow],
        activities=[activities.select, activities.sync],
    ):
        result = await client.execute_workflow(
            SyncSocialAccountContentMetricsWorkflow.__name__,
            SyncSocialAccountContentMetricsWorkflowInput(
                creator_id=CREATOR_ID, social_account_id=ACCOUNT_ID, max_items=3
            ),
            id=f"metrics-test-{uuid4()}",
            task_queue=queue,
            execution_timeout=timedelta(minutes=2),
            result_type=SyncSocialAccountContentMetricsWorkflowResult,
        )
    assert (
        result.items_selected,
        result.items_succeeded,
        result.items_failed,
        result.metrics_persisted,
    ) == (3, 2, 1, 4)


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_metrics_workflow_accepts_maximum_bound_against_temporal() -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("set RUN_TEMPORAL_INTEGRATION=1")
    activities = Activities([])
    client = await Client.connect("localhost:7233", namespace="default")
    queue = f"{CONTENT_INGESTION_TASK_QUEUE}-metrics-limit-test-{uuid4()}"
    async with Worker(
        client,
        task_queue=queue,
        workflows=[SyncSocialAccountContentMetricsWorkflow],
        activities=[activities.select, activities.sync],
    ):
        result = await client.execute_workflow(
            SyncSocialAccountContentMetricsWorkflow.__name__,
            SyncSocialAccountContentMetricsWorkflowInput(
                creator_id=CREATOR_ID, social_account_id=ACCOUNT_ID, max_items=50
            ),
            id=f"metrics-limit-test-{uuid4()}",
            task_queue=queue,
            execution_timeout=timedelta(minutes=2),
            result_type=SyncSocialAccountContentMetricsWorkflowResult,
        )
    assert result.items_selected == 0
