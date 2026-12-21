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
from app.workflows.incremental_content_sync import (
    IncrementalSocialAccountContentSyncWorkflow,
    IncrementalSocialAccountContentSyncWorkflowInput,
    IncrementalSocialAccountContentSyncWorkflowResult,
    incremental_content_sync_workflow_id,
)
from app.workflows.metric_horizon_collection import MetricHorizonCollectionWorkflow
from app.workflows.sync_state import (
    COMPLETE_CONTENT_SYNC_STATE_ACTIVITY,
    LOAD_CONTENT_SYNC_STATE_ACTIVITY,
    CompleteContentSyncStateInput,
    ContentSyncStateSnapshot,
)
from content_sync_temporal_fixture import (
    unavailable_horizon_content,
    unexpected_horizon_collection,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
ACCOUNT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")


class PageActivity:
    def __init__(self, pages: Sequence[tuple[tuple[str, ...], str | None]]) -> None:
        self._pages = pages
        self.calls: list[SyncSocialAccountContentPageWorkflowInput] = []

    @activity.defn(name=SYNC_CONTENT_PAGE_ACTIVITY)
    async def run(
        self, data: SyncSocialAccountContentPageWorkflowInput
    ) -> SyncSocialAccountContentPageWorkflowResult:
        self.calls.append(data)
        ids, cursor = self._pages[len(self.calls) - 1]
        return SyncSocialAccountContentPageWorkflowResult(
            social_account_id=data.social_account_id,
            content_item_ids=tuple(uuid4() for _ in ids),
            provider_content_ids=ids,
            next_cursor=cursor,
            created_count=len(ids),
            updated_count=0,
            completed_at="",
        )


class RetryOncePageActivity(PageActivity):
    def __init__(self, pages: Sequence[tuple[tuple[str, ...], str | None]]) -> None:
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


class StateActivity:
    def __init__(self, anchor: str | None) -> None:
        self.anchor = anchor
        self.completed: list[CompleteContentSyncStateInput] = []

    @activity.defn(name=LOAD_CONTENT_SYNC_STATE_ACTIVITY)
    async def load(self, _: UUID) -> ContentSyncStateSnapshot:
        return ContentSyncStateSnapshot(latest_known_provider_content_id=self.anchor)

    @activity.defn(name=COMPLETE_CONTENT_SYNC_STATE_ACTIVITY)
    async def complete(self, data: CompleteContentSyncStateInput) -> None:
        self.completed.append(data)


def test_incremental_workflow_id_is_stable_and_account_scoped() -> None:
    data = workflow_input()
    assert incremental_content_sync_workflow_id(data) == incremental_content_sync_workflow_id(data)
    assert incremental_content_sync_workflow_id(data).endswith(str(ACCOUNT_ID))


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_incremental_sync_stops_at_boundary_and_updates_state() -> None:
    pages = PageActivity(((("new", "old"), "next"),))
    state = StateActivity("old")
    result = await run_workflow(pages, state, workflow_input())

    assert result.pages_processed == 1
    assert result.reached_previous_boundary
    assert result.reconciliation_state_updated
    assert not result.truncated_by_max_pages
    assert [call.cursor for call in pages.calls] == [None]
    assert state.completed[0].latest_known_provider_content_id == "new"


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_incremental_sync_follows_pages_until_boundary() -> None:
    pages = PageActivity(((("new",), "cursor-1"), (("old",), None)))
    state = StateActivity("old")
    result = await run_workflow(pages, state, workflow_input(max_pages=3))

    assert result.pages_processed == 2
    assert result.created_count == 2
    assert result.known_items_seen == 1
    assert [call.cursor for call in pages.calls] == [None, "cursor-1"]
    assert len(state.completed) == 1


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_incremental_sync_no_state_is_safe_noop() -> None:
    pages = PageActivity(((("new",), None),))
    state = StateActivity(None)
    result = await run_workflow(pages, state, workflow_input())

    assert result.pages_processed == 0
    assert not result.reconciliation_state_updated
    assert pages.calls == []
    assert state.completed == []


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_incremental_sync_truncation_does_not_advance_state() -> None:
    pages = PageActivity(((("new",), "cursor-1"), (("newer",), "cursor-2")))
    state = StateActivity("old")
    result = await run_workflow(pages, state, workflow_input(max_pages=2))

    assert result.truncated_by_max_pages
    assert not result.reconciliation_state_updated
    assert state.completed == []


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_incremental_sync_retries_transient_page_failure() -> None:
    pages = RetryOncePageActivity(((("new", "old"), None),))
    state = StateActivity("old")
    result = await run_workflow(pages, state, workflow_input())

    assert result.reached_previous_boundary
    assert pages.attempts == 2


async def run_workflow(
    pages: PageActivity,
    state: StateActivity,
    data: IncrementalSocialAccountContentSyncWorkflowInput,
) -> IncrementalSocialAccountContentSyncWorkflowResult:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("set RUN_TEMPORAL_INTEGRATION=1 to run Temporal integration tests")
    client = await Client.connect("localhost:7233", namespace="default")
    task_queue = f"{CONTENT_INGESTION_TASK_QUEUE}-incremental-test-{uuid4()}"
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[
            IncrementalSocialAccountContentSyncWorkflow,
            SyncSocialAccountContentPageWorkflow,
            MetricHorizonCollectionWorkflow,
        ],
        activities=[
            unavailable_horizon_content,
            unexpected_horizon_collection,
            pages.run,
            state.load,
            state.complete,
        ],
    ):
        return await client.execute_workflow(
            IncrementalSocialAccountContentSyncWorkflow.__name__,
            data,
            id=f"incremental-workflow-test-{uuid4()}",
            task_queue=task_queue,
            execution_timeout=timedelta(minutes=2),
            result_type=IncrementalSocialAccountContentSyncWorkflowResult,
        )


def workflow_input(*, max_pages: int = 3) -> IncrementalSocialAccountContentSyncWorkflowInput:
    return IncrementalSocialAccountContentSyncWorkflowInput(
        creator_id=CREATOR_ID,
        social_account_id=ACCOUNT_ID,
        page_size=25,
        max_pages=max_pages,
    )
