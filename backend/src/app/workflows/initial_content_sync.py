"""Deterministic, bounded orchestration of canonical content-page synchronization."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from temporalio import workflow
from temporalio.common import RetryPolicy

from app.social.application.initial_content_sync_requests import (
    DEFAULT_INITIAL_SYNC_MAX_PAGES,
    MAX_INITIAL_SYNC_MAX_PAGES,
)
from app.workflows.content_page_sync import (
    SyncSocialAccountContentPageWorkflow,
    SyncSocialAccountContentPageWorkflowInput,
    SyncSocialAccountContentPageWorkflowResult,
)
from app.workflows.sync_state import (
    COMPLETE_CONTENT_SYNC_STATE_ACTIVITY,
    CompleteContentSyncStateInput,
)


@dataclass(frozen=True, kw_only=True)
class InitialSocialAccountContentSyncWorkflowInput:
    creator_id: UUID
    social_account_id: UUID
    page_size: int | None = None
    max_pages: int = DEFAULT_INITIAL_SYNC_MAX_PAGES


@dataclass(frozen=True, kw_only=True)
class InitialSocialAccountContentSyncWorkflowResult:
    social_account_id: UUID
    pages_processed: int
    created_count: int
    updated_count: int
    skipped_count: int
    total_content_seen: int
    terminal_cursor: str | None
    truncated_by_max_pages: bool
    completed_at: str


def initial_content_sync_workflow_id(data: InitialSocialAccountContentSyncWorkflowInput) -> str:
    """Use one stable account-scoped ID to prevent concurrent initial crawls."""

    return f"initial-content-sync:{data.social_account_id}"


@workflow.defn
class InitialSocialAccountContentSyncWorkflow:
    """Run a bounded sequence of existing idempotent page-sync activities."""

    @workflow.run
    async def run(
        self, data: InitialSocialAccountContentSyncWorkflowInput
    ) -> InitialSocialAccountContentSyncWorkflowResult:
        if not 1 <= data.max_pages <= MAX_INITIAL_SYNC_MAX_PAGES:
            raise ValueError("max_pages must be within the configured initial-sync bounds")

        workflow.logger.info(
            "Starting initial content sync for social account %s", data.social_account_id
        )
        cursor: str | None = None
        pages_processed = 0
        created_count = 0
        updated_count = 0
        total_content_seen = 0
        newest_provider_content_id: str | None = None

        while pages_processed < data.max_pages:
            page_input = SyncSocialAccountContentPageWorkflowInput(
                creator_id=data.creator_id,
                social_account_id=data.social_account_id,
                cursor=cursor,
                page_size=data.page_size,
            )
            page = await workflow.execute_child_workflow(
                SyncSocialAccountContentPageWorkflow.__name__,
                page_input,
                result_type=SyncSocialAccountContentPageWorkflowResult,
            )
            pages_processed += 1
            created_count += page.created_count
            updated_count += page.updated_count
            total_content_seen += len(page.content_item_ids)
            if newest_provider_content_id is None and page.provider_content_ids:
                newest_provider_content_id = page.provider_content_ids[0]
            cursor = page.next_cursor
            workflow.logger.info(
                "Initial sync page completed for account %s: page=%s created=%s updated=%s",
                data.social_account_id,
                pages_processed,
                created_count,
                updated_count,
            )
            if cursor is None:
                await workflow.execute_activity(
                    COMPLETE_CONTENT_SYNC_STATE_ACTIVITY,
                    CompleteContentSyncStateInput(
                        social_account_id=data.social_account_id,
                        latest_known_provider_content_id=newest_provider_content_id,
                        pages_processed=pages_processed,
                        created_count=created_count,
                        updated_count=updated_count,
                    ),
                    start_to_close_timeout=timedelta(seconds=30),
                )
                return _result(
                    data,
                    pages_processed,
                    created_count,
                    updated_count,
                    total_content_seen,
                    terminal_cursor=None,
                    truncated_by_max_pages=False,
                )

        workflow.logger.info(
            "Initial content sync reached max pages for social account %s: pages=%s",
            data.social_account_id,
            pages_processed,
        )
        return _result(
            data,
            pages_processed,
            created_count,
            updated_count,
            total_content_seen,
            terminal_cursor=cursor,
            truncated_by_max_pages=True,
        )


def content_page_sync_retry_policy() -> RetryPolicy:
    return RetryPolicy(
        initial_interval=timedelta(seconds=1),
        backoff_coefficient=2.0,
        maximum_attempts=3,
        non_retryable_error_types=[
            "ContentSyncPermanentError",
            "ProviderConfigurationError",
            "ProviderMalformedResponseError",
        ],
    )


def _result(
    data: InitialSocialAccountContentSyncWorkflowInput,
    pages_processed: int,
    created_count: int,
    updated_count: int,
    total_content_seen: int,
    *,
    terminal_cursor: str | None,
    truncated_by_max_pages: bool,
) -> InitialSocialAccountContentSyncWorkflowResult:
    return InitialSocialAccountContentSyncWorkflowResult(
        social_account_id=data.social_account_id,
        pages_processed=pages_processed,
        created_count=created_count,
        updated_count=updated_count,
        # Provider-filtered skips are not exposed by the existing page use case.
        skipped_count=0,
        total_content_seen=total_content_seen,
        terminal_cursor=terminal_cursor,
        truncated_by_max_pages=truncated_by_max_pages,
        completed_at=workflow.now().isoformat(),
    )
