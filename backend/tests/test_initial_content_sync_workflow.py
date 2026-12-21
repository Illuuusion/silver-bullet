from collections.abc import Sequence
from datetime import timedelta
from os import environ
from uuid import UUID, uuid4

import pytest
from temporalio import activity
from temporalio.client import Client
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

from app.workflows.content_page_sync import (
    CONTENT_INGESTION_TASK_QUEUE,
    SYNC_CONTENT_PAGE_ACTIVITY,
    SyncSocialAccountContentPageWorkflow,
    SyncSocialAccountContentPageWorkflowInput,
    SyncSocialAccountContentPageWorkflowResult,
)
from app.workflows.initial_content_sync import (
    InitialSocialAccountContentSyncWorkflow,
    InitialSocialAccountContentSyncWorkflowInput,
    InitialSocialAccountContentSyncWorkflowResult,
    content_page_sync_retry_policy,
    initial_content_sync_workflow_id,
)
from app.workflows.metric_horizon_collection import MetricHorizonCollectionWorkflow
from app.workflows.sync_state import (
    COMPLETE_CONTENT_SYNC_STATE_ACTIVITY,
    CompleteContentSyncStateInput,
)
from content_sync_temporal_fixture import (
    unavailable_horizon_content,
    unexpected_horizon_collection,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
ACCOUNT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")


class SequencedPageActivity:
    def __init__(self, pages: Sequence[str | None]) -> None:
        self._pages = pages
        self.calls: list[SyncSocialAccountContentPageWorkflowInput] = []

    @activity.defn(name=SYNC_CONTENT_PAGE_ACTIVITY)
    async def run(
        self, data: SyncSocialAccountContentPageWorkflowInput
    ) -> SyncSocialAccountContentPageWorkflowResult:
        self.calls.append(data)
        index = len(self.calls) - 1
        return SyncSocialAccountContentPageWorkflowResult(
            social_account_id=data.social_account_id,
            content_item_ids=(uuid4(),),
            provider_content_ids=(f"provider-{index}",),
            next_cursor=self._pages[index],
            created_count=1,
            updated_count=1 if index else 0,
            completed_at="",
        )


class RetryOncePageActivity(SequencedPageActivity):
    def __init__(self, pages: Sequence[str | None]) -> None:
        super().__init__(pages)
        self.attempts = 0

    @activity.defn(name=SYNC_CONTENT_PAGE_ACTIVITY)
    async def run(
        self, data: SyncSocialAccountContentPageWorkflowInput
    ) -> SyncSocialAccountContentPageWorkflowResult:
        self.attempts += 1
        if self.attempts == 1:
            raise ApplicationError("temporary", type="ContentSyncTransientError")
        return await super().run(data)


class RecordingSyncStateActivity:
    def __init__(self) -> None:
        self.completed: list[CompleteContentSyncStateInput] = []

    @activity.defn(name=COMPLETE_CONTENT_SYNC_STATE_ACTIVITY)
    async def complete(self, data: CompleteContentSyncStateInput) -> None:
        self.completed.append(data)


def test_initial_sync_workflow_id_is_stable_and_account_scoped() -> None:
    data = workflow_input()
    assert initial_content_sync_workflow_id(data) == initial_content_sync_workflow_id(data)
    assert initial_content_sync_workflow_id(data).endswith(str(ACCOUNT_ID))
    assert "token" not in initial_content_sync_workflow_id(data)


def test_initial_sync_keeps_permanent_page_failures_non_retryable() -> None:
    policy = content_page_sync_retry_policy()
    assert policy.maximum_attempts == 3
    assert policy.non_retryable_error_types == [
        "ContentSyncPermanentError",
        "ProviderConfigurationError",
        "ProviderMalformedResponseError",
    ]


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_initial_sync_terminal_page_and_retry_complete_against_temporal() -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("set RUN_TEMPORAL_INTEGRATION=1 to run Temporal integration tests")
    activity_impl = RetryOncePageActivity((None,))
    state_activity = RecordingSyncStateActivity()
    result = await run_workflow(activity_impl, workflow_input(), state_activity)

    assert result.pages_processed == 1
    assert result.created_count == 1
    assert result.updated_count == 0
    assert result.total_content_seen == 1
    assert result.terminal_cursor is None
    assert not result.truncated_by_max_pages
    assert activity_impl.attempts == 2
    assert len(state_activity.completed) == 1
    assert state_activity.completed[0].latest_known_provider_content_id == "provider-0"


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_initial_sync_follows_multiple_cursors_against_temporal() -> None:
    activity_impl = SequencedPageActivity(("after-1", "after-2", None))
    state_activity = RecordingSyncStateActivity()
    result = await run_workflow(activity_impl, workflow_input(max_pages=5), state_activity)

    assert result.pages_processed == 3
    assert result.created_count == 3
    assert result.updated_count == 2
    assert result.total_content_seen == 3
    assert not result.truncated_by_max_pages
    assert [call.cursor for call in activity_impl.calls] == [None, "after-1", "after-2"]
    assert len(state_activity.completed) == 1
    assert state_activity.completed[0].latest_known_provider_content_id == "provider-0"


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_initial_sync_stops_at_max_pages_against_temporal() -> None:
    activity_impl = SequencedPageActivity(("after-1", "after-2", "after-3"))
    state_activity = RecordingSyncStateActivity()
    result = await run_workflow(activity_impl, workflow_input(max_pages=2), state_activity)

    assert result.pages_processed == 2
    assert result.terminal_cursor == "after-2"
    assert result.truncated_by_max_pages
    assert [call.cursor for call in activity_impl.calls] == [None, "after-1"]
    assert state_activity.completed == []


async def run_workflow(
    activity_impl: SequencedPageActivity,
    data: InitialSocialAccountContentSyncWorkflowInput,
    state_activity: RecordingSyncStateActivity,
) -> InitialSocialAccountContentSyncWorkflowResult:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("set RUN_TEMPORAL_INTEGRATION=1 to run Temporal integration tests")
    client = await Client.connect("localhost:7233", namespace="default")
    task_queue = f"{CONTENT_INGESTION_TASK_QUEUE}-initial-test-{uuid4()}"
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[
            InitialSocialAccountContentSyncWorkflow,
            SyncSocialAccountContentPageWorkflow,
            MetricHorizonCollectionWorkflow,
        ],
        activities=[
            unavailable_horizon_content,
            unexpected_horizon_collection,
            activity_impl.run,
            state_activity.complete,
        ],
    ):
        return await client.execute_workflow(
            InitialSocialAccountContentSyncWorkflow.__name__,
            data,
            id=f"initial-workflow-test-{uuid4()}",
            task_queue=task_queue,
            execution_timeout=timedelta(minutes=2),
            result_type=InitialSocialAccountContentSyncWorkflowResult,
        )


def workflow_input(*, max_pages: int = 3) -> InitialSocialAccountContentSyncWorkflowInput:
    return InitialSocialAccountContentSyncWorkflowInput(
        creator_id=CREATOR_ID,
        social_account_id=ACCOUNT_ID,
        page_size=25,
        max_pages=max_pages,
    )
