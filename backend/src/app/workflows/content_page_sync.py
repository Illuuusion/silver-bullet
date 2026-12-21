"""Deterministic Temporal orchestration for one bounded content page."""

from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

from temporalio import workflow
from temporalio.common import RetryPolicy

from app.workflows.metric_horizon_collection import (
    start_metric_horizon_collection,
)

CONTENT_INGESTION_TASK_QUEUE = "social-ingestion"
SYNC_CONTENT_PAGE_ACTIVITY = "sync_social_account_content_page"


@dataclass(frozen=True, kw_only=True)
class SyncSocialAccountContentPageWorkflowInput:
    creator_id: UUID
    social_account_id: UUID
    cursor: str | None = None
    page_size: int | None = None


@dataclass(frozen=True, kw_only=True)
class SyncSocialAccountContentPageWorkflowResult:
    social_account_id: UUID
    content_item_ids: tuple[UUID, ...]
    next_cursor: str | None
    created_count: int
    updated_count: int
    completed_at: str
    provider_content_ids: tuple[str, ...] = ()


def content_page_sync_workflow_id(data: SyncSocialAccountContentPageWorkflowInput) -> str:
    """Serialize account/page identity without leaking provider credentials into Temporal."""

    page_identity = data.cursor or "first-page"
    cursor_hash = sha256(page_identity.encode()).hexdigest()[:16]
    return f"content-page-sync:{data.social_account_id}:{cursor_hash}"


@workflow.defn
class SyncSocialAccountContentPageWorkflow:
    """Coordinate one retry-safe activity; all external effects stay in that activity."""

    @workflow.run
    async def run(
        self, data: SyncSocialAccountContentPageWorkflowInput
    ) -> SyncSocialAccountContentPageWorkflowResult:
        workflow.logger.info(
            "Starting content page sync workflow for social account %s", data.social_account_id
        )
        result = await workflow.execute_activity(
            SYNC_CONTENT_PAGE_ACTIVITY,
            data,
            start_to_close_timeout=timedelta(seconds=60),
            schedule_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(seconds=1),
                backoff_coefficient=2.0,
                maximum_attempts=3,
                non_retryable_error_types=[
                    "ContentSyncPermanentError",
                    "ProviderConfigurationError",
                    "ProviderMalformedResponseError",
                ],
            ),
            result_type=SyncSocialAccountContentPageWorkflowResult,
        )
        workflow.logger.info(
            "Completed content page sync workflow for social account %s: created=%s updated=%s",
            data.social_account_id,
            result.created_count,
            result.updated_count,
        )
        for content_item_id in result.content_item_ids:
            await start_metric_horizon_collection(data.creator_id, content_item_id)
        return SyncSocialAccountContentPageWorkflowResult(
            social_account_id=result.social_account_id,
            content_item_ids=result.content_item_ids,
            provider_content_ids=result.provider_content_ids,
            next_cursor=result.next_cursor,
            created_count=result.created_count,
            updated_count=result.updated_count,
            completed_at=workflow.now().isoformat(),
        )
