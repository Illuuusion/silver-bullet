"""Publication-age metric collection for canonical comparable horizons."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from temporalio import workflow
from temporalio.common import RetryPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import ActivityError, CancelledError, WorkflowAlreadyStartedError

from app.analytics.metric_horizons import (
    METRIC_HORIZON_AGES,
    METRIC_HORIZON_TOLERANCES,
    MetricHorizon,
)

GET_METRIC_HORIZON_CONTENT_ACTIVITY = "get_metric_horizon_content"
COLLECT_METRIC_HORIZON_ACTIVITY = "collect_metric_horizon"
METRIC_HORIZON_COLLECTION_REQUESTED = "content.metric_horizon_collection.requested"


@dataclass(frozen=True, kw_only=True)
class MetricHorizonCollectionWorkflowInput:
    creator_id: UUID
    content_item_id: UUID


@dataclass(frozen=True, kw_only=True)
class MetricHorizonContentActivityResult:
    published_at: datetime | None


@dataclass(frozen=True, kw_only=True)
class CollectMetricHorizonActivityInput:
    creator_id: UUID
    content_item_id: UUID
    horizon: MetricHorizon
    deadline: datetime


@dataclass(frozen=True, kw_only=True)
class CollectMetricHorizonActivityResult:
    attempted: bool
    metrics_persisted: int


@dataclass(frozen=True, kw_only=True)
class MetricHorizonCollectionWorkflowResult:
    content_item_id: UUID
    attempted_horizons: tuple[MetricHorizon, ...]
    metrics_persisted: int
    completed_at: str


def metric_horizon_collection_workflow_id(data: MetricHorizonCollectionWorkflowInput) -> str:
    return f"metric-horizon-collection:{data.content_item_id}"


def horizon_checkpoint_time(published_at: datetime, horizon: MetricHorizon) -> datetime:
    """Return the target collection time from the canonical publication timestamp."""

    return published_at + METRIC_HORIZON_AGES[horizon]


def metric_horizon_collection_state(
    published_at: datetime | None, now: datetime, horizon: MetricHorizon
) -> str:
    """Classify a canonical horizon as unavailable, missed, open, or future."""

    if published_at is None:
        return "unavailable"
    target = horizon_checkpoint_time(published_at, horizon)
    if now < target:
        return "future"
    if now <= target + METRIC_HORIZON_TOLERANCES[horizon]:
        return "open"
    return "missed"


def activity_error_is_cancellation(error: ActivityError) -> bool:
    return isinstance(error.__cause__, CancelledError)


async def start_metric_horizon_collection(creator_id: UUID, content_item_id: UUID) -> None:
    """Start the stable per-content child workflow without waiting for its timers."""

    data = MetricHorizonCollectionWorkflowInput(
        creator_id=creator_id, content_item_id=content_item_id
    )
    try:
        await workflow.start_child_workflow(
            MetricHorizonCollectionWorkflow.run,
            data,
            id=metric_horizon_collection_workflow_id(data),
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            parent_close_policy=workflow.ParentClosePolicy.ABANDON,
        )
    except WorkflowAlreadyStartedError:
        return


@workflow.defn
class MetricHorizonCollectionWorkflow:
    """Make at most one collection attempt per still-open canonical horizon."""

    @workflow.run
    async def run(
        self, data: MetricHorizonCollectionWorkflowInput
    ) -> MetricHorizonCollectionWorkflowResult:
        content = await workflow.execute_activity(
            GET_METRIC_HORIZON_CONTENT_ACTIVITY,
            data,
            start_to_close_timeout=timedelta(seconds=30),
            result_type=MetricHorizonContentActivityResult,
        )
        if content.published_at is None:
            return MetricHorizonCollectionWorkflowResult(
                content_item_id=data.content_item_id,
                attempted_horizons=(),
                metrics_persisted=0,
                completed_at=workflow.now().isoformat(),
            )

        attempted: list[MetricHorizon] = []
        metrics_persisted = 0
        for horizon in MetricHorizon:
            target = horizon_checkpoint_time(content.published_at, horizon)
            deadline = target + METRIC_HORIZON_TOLERANCES[horizon]
            now = workflow.now()
            state = metric_horizon_collection_state(content.published_at, now, horizon)
            if state == "missed":
                continue
            if state == "future":
                await workflow.sleep(target - now)
            try:
                result = await workflow.execute_activity(
                    COLLECT_METRIC_HORIZON_ACTIVITY,
                    CollectMetricHorizonActivityInput(
                        creator_id=data.creator_id,
                        content_item_id=data.content_item_id,
                        horizon=horizon,
                        deadline=deadline,
                    ),
                    start_to_close_timeout=timedelta(seconds=90),
                    schedule_to_close_timeout=timedelta(minutes=5),
                    retry_policy=RetryPolicy(
                        initial_interval=timedelta(seconds=1),
                        maximum_attempts=3,
                        non_retryable_error_types=["MetricsSyncPermanentError"],
                    ),
                    result_type=CollectMetricHorizonActivityResult,
                )
            except ActivityError as error:
                if activity_error_is_cancellation(error):
                    raise
                continue
            if result.attempted:
                attempted.append(horizon)
                metrics_persisted += result.metrics_persisted
        return MetricHorizonCollectionWorkflowResult(
            content_item_id=data.content_item_id,
            attempted_horizons=tuple(attempted),
            metrics_persisted=metrics_persisted,
            completed_at=workflow.now().isoformat(),
        )
