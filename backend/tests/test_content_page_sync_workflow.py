from collections.abc import Coroutine
from datetime import timedelta
from os import environ
from typing import Protocol
from uuid import UUID, uuid4

import pytest
from temporalio import activity
from temporalio.client import Client
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

from app.social.application.content_listing_dtos import ContentPagePersistenceResult
from app.social.application.dtos import ContentItemRecord
from app.social.application.errors import ContentSyncError, OAuthProviderError
from app.workflows.content_page_sync import (
    CONTENT_INGESTION_TASK_QUEUE,
    SYNC_CONTENT_PAGE_ACTIVITY,
    SyncSocialAccountContentPageWorkflow,
    SyncSocialAccountContentPageWorkflowInput,
    SyncSocialAccountContentPageWorkflowResult,
    content_page_sync_workflow_id,
)
from app.workflows.content_page_sync_activities import ContentPageSyncActivities
from app.workflows.metric_horizon_collection import MetricHorizonCollectionWorkflow
from content_sync_temporal_fixture import (
    unavailable_horizon_content,
    unexpected_horizon_collection,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
ACCOUNT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")
CONTENT_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")


class ContentPageSyncService(Protocol):
    def execute(self, data: object) -> Coroutine[object, object, ContentPagePersistenceResult]: ...


class FakeContentPageSyncService:
    def __init__(self, result: ContentPagePersistenceResult | Exception) -> None:
        self.result = result
        self.calls: list[object] = []

    async def execute(self, data: object) -> ContentPagePersistenceResult:
        self.calls.append(data)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.mark.asyncio
async def test_content_page_sync_activity_delegates_to_existing_use_case() -> None:
    service = FakeContentPageSyncService(success_result())
    activity = ContentPageSyncActivities(service)  # pyright: ignore[reportArgumentType]

    result = await activity.sync_social_account_content_page(workflow_input())

    assert result.social_account_id == ACCOUNT_ID
    assert result.content_item_ids == (CONTENT_ID,)
    assert result.created_count == 1
    assert result.updated_count == 0
    assert len(service.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_type", "non_retryable"),
    [
        (ContentSyncError("social_account_not_owned"), "ContentSyncPermanentError", True),
        (OAuthProviderError("malformed_response"), "ProviderMalformedResponseError", True),
        (
            OAuthProviderError("authentication_or_permission_failure"),
            "ProviderConfigurationError",
            True,
        ),
        (OAuthProviderError("rate_limited"), "ContentSyncTransientError", False),
    ],
)
async def test_content_page_sync_activity_classifies_retryability(
    error: Exception, expected_type: str, non_retryable: bool
) -> None:
    activity = ContentPageSyncActivities(FakeContentPageSyncService(error))  # pyright: ignore[reportArgumentType]

    with pytest.raises(ApplicationError) as raised:
        await activity.sync_social_account_content_page(workflow_input())

    assert raised.value.type == expected_type
    assert raised.value.non_retryable is non_retryable
    assert "token" not in str(raised.value) and "secret" not in str(raised.value)


def test_content_page_sync_workflow_id_is_stable_and_cursor_scoped() -> None:
    first_page = workflow_input()
    same_first_page = workflow_input()
    next_page = workflow_input(cursor="after-1")

    assert content_page_sync_workflow_id(first_page) == content_page_sync_workflow_id(
        same_first_page
    )
    assert content_page_sync_workflow_id(first_page) != content_page_sync_workflow_id(next_page)
    assert "token" not in content_page_sync_workflow_id(first_page)
    assert SYNC_CONTENT_PAGE_ACTIVITY == "sync_social_account_content_page"


@activity.defn(name=SYNC_CONTENT_PAGE_ACTIVITY)
async def successful_content_page_sync_activity(
    data: SyncSocialAccountContentPageWorkflowInput,
) -> SyncSocialAccountContentPageWorkflowResult:
    return SyncSocialAccountContentPageWorkflowResult(
        social_account_id=data.social_account_id,
        content_item_ids=(CONTENT_ID,),
        provider_content_ids=("reel-1",),
        next_cursor="after-1",
        created_count=1,
        updated_count=0,
        completed_at="",
    )


class RetryOnceContentPageSyncActivity:
    def __init__(self) -> None:
        self.calls = 0

    @activity.defn(name=SYNC_CONTENT_PAGE_ACTIVITY)
    async def run(
        self, data: SyncSocialAccountContentPageWorkflowInput
    ) -> SyncSocialAccountContentPageWorkflowResult:
        self.calls += 1
        if self.calls == 1:
            raise ApplicationError("temporary failure", type="ContentSyncTransientError")
        return await successful_content_page_sync_activity(data)


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_content_page_sync_workflow_completes_against_local_temporal() -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("set RUN_TEMPORAL_INTEGRATION=1 to run Temporal integration tests")

    client = await Client.connect("localhost:7233", namespace="default")
    task_queue = f"{CONTENT_INGESTION_TASK_QUEUE}-test-{uuid4()}"
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[SyncSocialAccountContentPageWorkflow, MetricHorizonCollectionWorkflow],
        activities=[
            unavailable_horizon_content,
            unexpected_horizon_collection,
            successful_content_page_sync_activity,
        ],
    ):
        result = await client.execute_workflow(
            SyncSocialAccountContentPageWorkflow.__name__,
            workflow_input(),
            id=f"workflow-test-{uuid4()}",
            task_queue=task_queue,
            execution_timeout=timedelta(minutes=1),
            result_type=SyncSocialAccountContentPageWorkflowResult,
        )

    assert result.content_item_ids == (CONTENT_ID,)
    assert result.provider_content_ids == ("reel-1",)
    assert result.next_cursor == "after-1"
    assert result.completed_at


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_content_page_sync_workflow_retries_transient_activity_failure() -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("set RUN_TEMPORAL_INTEGRATION=1 to run Temporal integration tests")

    client = await Client.connect("localhost:7233", namespace="default")
    task_queue = f"{CONTENT_INGESTION_TASK_QUEUE}-retry-test-{uuid4()}"
    activity_impl = RetryOnceContentPageSyncActivity()
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[SyncSocialAccountContentPageWorkflow, MetricHorizonCollectionWorkflow],
        activities=[unavailable_horizon_content, unexpected_horizon_collection, activity_impl.run],
    ):
        result = await client.execute_workflow(
            SyncSocialAccountContentPageWorkflow.__name__,
            workflow_input(),
            id=f"workflow-retry-test-{uuid4()}",
            task_queue=task_queue,
            execution_timeout=timedelta(minutes=1),
            result_type=SyncSocialAccountContentPageWorkflowResult,
        )

    assert result.created_count == 1
    assert activity_impl.calls == 2


def workflow_input(*, cursor: str | None = None) -> SyncSocialAccountContentPageWorkflowInput:
    return SyncSocialAccountContentPageWorkflowInput(
        creator_id=CREATOR_ID, social_account_id=ACCOUNT_ID, cursor=cursor, page_size=25
    )


def success_result() -> ContentPagePersistenceResult:
    return ContentPagePersistenceResult(
        content_items=(
            ContentItemRecord(
                id=CONTENT_ID, social_account_id=ACCOUNT_ID, provider_content_id="reel-1"
            ),
        ),
        next_cursor="after-1",
        created_count=1,
        updated_count=0,
    )
