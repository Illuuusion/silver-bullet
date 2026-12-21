"""Deterministic bounded orchestration for canonical content metrics synchronization."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

SELECT_CONTENT_METRICS_ACTIVITY = "select_content_metrics"
SYNC_CONTENT_METRICS_ACTIVITY = "sync_content_metrics"
MAX_METRICS_SYNC_ITEMS = 50


@dataclass(frozen=True, kw_only=True)
class SyncSocialAccountContentMetricsWorkflowInput:
    creator_id: UUID
    social_account_id: UUID
    max_items: int = 20


@dataclass(frozen=True, kw_only=True)
class SyncContentMetricsActivityInput:
    creator_id: UUID
    content_item_id: UUID


@dataclass(frozen=True, kw_only=True)
class SyncContentMetricsActivityResult:
    content_item_id: UUID
    metrics_persisted: int


@dataclass(frozen=True, kw_only=True)
class SyncSocialAccountContentMetricsWorkflowResult:
    social_account_id: UUID
    items_selected: int
    items_succeeded: int
    items_failed: int
    metrics_persisted: int
    completed_at: str


def content_metrics_sync_workflow_id(data: SyncSocialAccountContentMetricsWorkflowInput) -> str:
    return f"content-metrics-sync:{data.social_account_id}"


@workflow.defn
class SyncSocialAccountContentMetricsWorkflow:
    @workflow.run
    async def run(
        self, data: SyncSocialAccountContentMetricsWorkflowInput
    ) -> SyncSocialAccountContentMetricsWorkflowResult:
        if not 1 <= data.max_items <= MAX_METRICS_SYNC_ITEMS:
            raise ValueError("max_items must be within configured metrics-sync bounds")
        content_ids = await workflow.execute_activity(
            SELECT_CONTENT_METRICS_ACTIVITY,
            data,
            start_to_close_timeout=timedelta(seconds=30),
            result_type=list[UUID],
        )
        succeeded = failed = metrics = 0
        for content_id in content_ids:
            try:
                result = await workflow.execute_activity(
                    SYNC_CONTENT_METRICS_ACTIVITY,
                    SyncContentMetricsActivityInput(
                        creator_id=data.creator_id, content_item_id=content_id
                    ),
                    start_to_close_timeout=timedelta(seconds=90),
                    schedule_to_close_timeout=timedelta(minutes=5),
                    retry_policy=RetryPolicy(
                        initial_interval=timedelta(seconds=1),
                        maximum_attempts=3,
                        non_retryable_error_types=["MetricsSyncPermanentError"],
                    ),
                    result_type=SyncContentMetricsActivityResult,
                )
            except ActivityError:
                failed += 1
            else:
                succeeded += 1
                metrics += result.metrics_persisted
        return SyncSocialAccountContentMetricsWorkflowResult(
            social_account_id=data.social_account_id,
            items_selected=len(content_ids),
            items_succeeded=succeeded,
            items_failed=failed,
            metrics_persisted=metrics,
            completed_at=workflow.now().isoformat(),
        )
