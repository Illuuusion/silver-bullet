import asyncio
from datetime import UTC, datetime, timedelta
from os import environ
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select
from temporalio import activity
from temporalio.client import Client, WorkflowFailureError
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import CancelledError
from temporalio.worker import Worker

from app.content.models import (
    ContentItem,
    ContentKind,
    MetricHorizonCollectionAttempt,
    MetricSnapshot,
)
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal
from app.social.application.metrics_dtos import SyncContentMetricsResult
from app.social.models import SocialAccount, SocialPlatform
from app.workflows.content_metrics_sync_activities import ContentMetricsSyncActivities
from app.workflows.content_page_sync import (
    CONTENT_INGESTION_TASK_QUEUE,
    SYNC_CONTENT_PAGE_ACTIVITY,
    SyncSocialAccountContentPageWorkflow,
    SyncSocialAccountContentPageWorkflowInput,
    SyncSocialAccountContentPageWorkflowResult,
    content_page_sync_workflow_id,
)
from app.workflows.initial_content_sync import (
    InitialSocialAccountContentSyncWorkflow,
    InitialSocialAccountContentSyncWorkflowInput,
    InitialSocialAccountContentSyncWorkflowResult,
)
from app.workflows.metric_horizon_collection import (
    COLLECT_METRIC_HORIZON_ACTIVITY,
    GET_METRIC_HORIZON_CONTENT_ACTIVITY,
    CollectMetricHorizonActivityInput,
    CollectMetricHorizonActivityResult,
    MetricHorizonCollectionWorkflow,
    MetricHorizonCollectionWorkflowInput,
    MetricHorizonContentActivityResult,
    metric_horizon_collection_workflow_id,
)
from app.workflows.metric_horizon_collection_activities import MetricHorizonCollectionActivities
from app.workflows.sync_state import (
    COMPLETE_CONTENT_SYNC_STATE_ACTIVITY,
    CompleteContentSyncStateInput,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
ACCOUNT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")
CONTENT_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")


def _require_temporal() -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("set RUN_TEMPORAL_INTEGRATION=1 to run Temporal integration tests")


def _require_temporal_postgres() -> None:
    _require_temporal()
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")


class HorizonActivities:
    def __init__(self) -> None:
        self.collect_started = asyncio.Event()
        self.release_collect = asyncio.Event()

    @activity.defn(name=GET_METRIC_HORIZON_CONTENT_ACTIVITY)
    async def content(
        self, _: MetricHorizonCollectionWorkflowInput
    ) -> MetricHorizonContentActivityResult:
        return MetricHorizonContentActivityResult(
            published_at=datetime.now(UTC) - timedelta(hours=24)
        )

    @activity.defn(name=COLLECT_METRIC_HORIZON_ACTIVITY)
    async def collect(
        self, _: CollectMetricHorizonActivityInput
    ) -> CollectMetricHorizonActivityResult:
        self.collect_started.set()
        await self.release_collect.wait()
        return CollectMetricHorizonActivityResult(attempted=True, metrics_persisted=1)


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_horizon_activity_cancellation_cancels_workflow_against_temporal() -> None:
    _require_temporal()
    client = await Client.connect("localhost:7233", namespace="default")
    queue = f"{CONTENT_INGESTION_TASK_QUEUE}-horizon-cancel-{uuid4()}"
    activities = HorizonActivities()
    async with Worker(
        client,
        task_queue=queue,
        workflows=[MetricHorizonCollectionWorkflow],
        activities=[activities.content, activities.collect],
    ):
        handle = await client.start_workflow(
            MetricHorizonCollectionWorkflow.__name__,
            MetricHorizonCollectionWorkflowInput(creator_id=CREATOR_ID, content_item_id=CONTENT_ID),
            id=f"horizon-cancel-{uuid4()}",
            task_queue=queue,
        )
        await asyncio.wait_for(activities.collect_started.wait(), timeout=10)
        await handle.cancel()
        with pytest.raises(WorkflowFailureError) as error:
            await handle.result()
        assert isinstance(error.value.cause, CancelledError)


class PageActivities:
    def __init__(self) -> None:
        self.direct_started = asyncio.Event()
        self.release_direct = asyncio.Event()

    @activity.defn(name=SYNC_CONTENT_PAGE_ACTIVITY)
    async def page(
        self, data: SyncSocialAccountContentPageWorkflowInput
    ) -> SyncSocialAccountContentPageWorkflowResult:
        if data.cursor == "direct":
            self.direct_started.set()
            await self.release_direct.wait()
        return SyncSocialAccountContentPageWorkflowResult(
            social_account_id=data.social_account_id,
            content_item_ids=(),
            next_cursor=None,
            created_count=1,
            updated_count=0,
            completed_at="",
        )

    @activity.defn(name=GET_METRIC_HORIZON_CONTENT_ACTIVITY)
    async def horizon_content(
        self, _: MetricHorizonCollectionWorkflowInput
    ) -> MetricHorizonContentActivityResult:
        return MetricHorizonContentActivityResult(published_at=None)

    @activity.defn(name=COMPLETE_CONTENT_SYNC_STATE_ACTIVITY)
    async def complete(self, _: CompleteContentSyncStateInput) -> None:
        return None


class DuplicateHorizonPageActivities(PageActivities):
    def __init__(self, content_item_id: UUID) -> None:
        super().__init__()
        self.content_item_id = content_item_id
        self.horizon_started = asyncio.Event()
        self.release_horizon = asyncio.Event()

    @activity.defn(name=SYNC_CONTENT_PAGE_ACTIVITY)
    async def page(
        self, data: SyncSocialAccountContentPageWorkflowInput
    ) -> SyncSocialAccountContentPageWorkflowResult:
        return SyncSocialAccountContentPageWorkflowResult(
            social_account_id=data.social_account_id,
            content_item_ids=(self.content_item_id,),
            next_cursor=None,
            created_count=1,
            updated_count=0,
            completed_at="",
        )

    @activity.defn(name=GET_METRIC_HORIZON_CONTENT_ACTIVITY)
    async def horizon_content(
        self, _: MetricHorizonCollectionWorkflowInput
    ) -> MetricHorizonContentActivityResult:
        self.horizon_started.set()
        await self.release_horizon.wait()
        return MetricHorizonContentActivityResult(published_at=None)


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_page_reconciliation_accepts_active_horizon_workflow_duplicate() -> None:
    _require_temporal()
    client = await Client.connect("localhost:7233", namespace="default")
    queue = f"{CONTENT_INGESTION_TASK_QUEUE}-horizon-duplicate-{uuid4()}"
    content_item_id = uuid4()
    activities = DuplicateHorizonPageActivities(content_item_id)
    horizon_input = MetricHorizonCollectionWorkflowInput(
        creator_id=CREATOR_ID, content_item_id=content_item_id
    )
    async with Worker(
        client,
        task_queue=queue,
        workflows=[SyncSocialAccountContentPageWorkflow, MetricHorizonCollectionWorkflow],
        activities=[activities.page, activities.horizon_content],
    ):
        active_horizon = await client.start_workflow(
            MetricHorizonCollectionWorkflow.__name__,
            horizon_input,
            id=metric_horizon_collection_workflow_id(horizon_input),
            task_queue=queue,
        )
        await asyncio.wait_for(activities.horizon_started.wait(), timeout=10)
        result = await client.execute_workflow(
            SyncSocialAccountContentPageWorkflow.__name__,
            SyncSocialAccountContentPageWorkflowInput(
                creator_id=CREATOR_ID, social_account_id=ACCOUNT_ID
            ),
            id=f"page-horizon-duplicate-{uuid4()}",
            task_queue=queue,
            result_type=SyncSocialAccountContentPageWorkflowResult,
        )
        activities.release_horizon.set()
        await active_horizon.result()

    assert result.content_item_ids == (content_item_id,)


class SparseMetricsService:
    def __init__(self, content_item_id: UUID) -> None:
        self.calls = 0
        self.content_item_id = content_item_id

    async def execute(self, data: object) -> SyncContentMetricsResult:
        self.calls += 1
        assert isinstance(data, object)
        return SyncContentMetricsResult(
            content_item_id=self.content_item_id,
            observed_at=datetime.now(UTC),
            metrics=(),
        )


@pytest.mark.temporal_integration
@pytest.mark.integration
@pytest.mark.asyncio
async def test_closed_horizon_workflow_does_not_refetch_sparse_response() -> None:
    _require_temporal_postgres()
    creator_id, account_id, content_id = uuid4(), uuid4(), uuid4()
    published_at = datetime.now(UTC) - timedelta(days=7, hours=1)
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="horizon lifecycle"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=published_at,
            )
        )
        await session.flush()
        session.add(
            ContentItem(
                id=content_id,
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(content_id),
                kind=ContentKind.SHORT_VIDEO,
                raw_payload={},
                fetched_at=published_at,
                published_at=published_at,
            )
        )
        await session.commit()
    service = SparseMetricsService(content_id)
    metrics_activity = ContentMetricsSyncActivities(service)  # type: ignore[arg-type]
    horizon_activity = MetricHorizonCollectionActivities(metrics_activity)
    data = MetricHorizonCollectionWorkflowInput(creator_id=creator_id, content_item_id=content_id)
    client = await Client.connect("localhost:7233", namespace="default")
    queue = f"{CONTENT_INGESTION_TASK_QUEUE}-sparse-lifecycle-{uuid4()}"
    try:
        async with Worker(
            client,
            task_queue=queue,
            workflows=[MetricHorizonCollectionWorkflow],
            activities=[
                horizon_activity.get_metric_horizon_content,
                horizon_activity.collect_metric_horizon,
            ],
        ):
            workflow_id = metric_horizon_collection_workflow_id(data)
            await client.execute_workflow(
                MetricHorizonCollectionWorkflow.__name__,
                data,
                id=workflow_id,
                task_queue=queue,
            )
            await client.execute_workflow(
                MetricHorizonCollectionWorkflow.__name__,
                data,
                id=workflow_id,
                task_queue=queue,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            )
        async with SessionLocal() as session:
            attempts = list(
                (
                    await session.scalars(
                        select(MetricHorizonCollectionAttempt).where(
                            MetricHorizonCollectionAttempt.content_item_id == content_id,
                            MetricHorizonCollectionAttempt.horizon == "7d",
                        )
                    )
                ).all()
            )
            snapshots = list(
                (
                    await session.scalars(
                        select(MetricSnapshot).where(MetricSnapshot.content_item_id == content_id)
                    )
                ).all()
            )
        assert service.calls == 1
        assert len(attempts) == 1
        assert snapshots == []
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()


@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_initial_crawl_page_does_not_conflict_with_active_direct_page_workflow() -> None:
    _require_temporal()
    client = await Client.connect("localhost:7233", namespace="default")
    queue = f"{CONTENT_INGESTION_TASK_QUEUE}-page-conflict-{uuid4()}"
    activities = PageActivities()
    direct_input = SyncSocialAccountContentPageWorkflowInput(
        creator_id=CREATOR_ID, social_account_id=ACCOUNT_ID, cursor="direct"
    )
    async with Worker(
        client,
        task_queue=queue,
        workflows=[
            SyncSocialAccountContentPageWorkflow,
            InitialSocialAccountContentSyncWorkflow,
            MetricHorizonCollectionWorkflow,
        ],
        activities=[activities.page, activities.horizon_content, activities.complete],
    ):
        direct = await client.start_workflow(
            SyncSocialAccountContentPageWorkflow.__name__,
            direct_input,
            id=content_page_sync_workflow_id(direct_input),
            task_queue=queue,
        )
        await asyncio.wait_for(activities.direct_started.wait(), timeout=10)
        result = await client.execute_workflow(
            InitialSocialAccountContentSyncWorkflow.__name__,
            InitialSocialAccountContentSyncWorkflowInput(
                creator_id=CREATOR_ID, social_account_id=ACCOUNT_ID, max_pages=1
            ),
            id=f"initial-page-conflict-{uuid4()}",
            task_queue=queue,
            result_type=InitialSocialAccountContentSyncWorkflowResult,
        )
        activities.release_direct.set()
        await direct.result()

    assert result.pages_processed == 1
    assert result.created_count == 1
