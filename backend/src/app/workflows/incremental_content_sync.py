"""Deterministic newest-first reconciliation against a durable provider content ID anchor."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from temporalio import workflow

from app.workflows.content_page_sync import (
    SyncSocialAccountContentPageWorkflow,
    SyncSocialAccountContentPageWorkflowInput,
    SyncSocialAccountContentPageWorkflowResult,
)
from app.workflows.sync_state import (
    COMPLETE_CONTENT_SYNC_STATE_ACTIVITY,
    LOAD_CONTENT_SYNC_STATE_ACTIVITY,
    CompleteContentSyncStateInput,
    ContentSyncStateSnapshot,
)

DEFAULT_INCREMENTAL_SYNC_MAX_PAGES = 5
MAX_INCREMENTAL_SYNC_MAX_PAGES = 100


@dataclass(frozen=True, kw_only=True)
class IncrementalSocialAccountContentSyncWorkflowInput:
    creator_id: UUID
    social_account_id: UUID
    page_size: int | None = None
    max_pages: int = DEFAULT_INCREMENTAL_SYNC_MAX_PAGES


@dataclass(frozen=True, kw_only=True)
class IncrementalSocialAccountContentSyncWorkflowResult:
    social_account_id: UUID
    pages_processed: int
    created_count: int
    updated_count: int
    skipped_count: int
    known_items_seen: int
    reached_previous_boundary: bool
    truncated_by_max_pages: bool
    reconciliation_state_updated: bool
    completed_at: str


def incremental_content_sync_workflow_id(
    data: IncrementalSocialAccountContentSyncWorkflowInput,
) -> str:
    return f"incremental-content-sync:{data.social_account_id}"


@workflow.defn
class IncrementalSocialAccountContentSyncWorkflow:
    @workflow.run
    async def run(
        self, data: IncrementalSocialAccountContentSyncWorkflowInput
    ) -> IncrementalSocialAccountContentSyncWorkflowResult:
        if not 1 <= data.max_pages <= MAX_INCREMENTAL_SYNC_MAX_PAGES:
            raise ValueError("max_pages must be within the configured incremental-sync bounds")
        state = await workflow.execute_activity(
            LOAD_CONTENT_SYNC_STATE_ACTIVITY,
            data.social_account_id,
            start_to_close_timeout=timedelta(seconds=30),
            result_type=ContentSyncStateSnapshot,
        )
        if state.latest_known_provider_content_id is None:
            return _result(data, 0, 0, 0, 0, False, False, False)

        cursor: str | None = None
        pages = created = updated = known = 0
        newest_provider_content_id: str | None = None
        while pages < data.max_pages:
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
            pages += 1
            created += page.created_count
            updated += page.updated_count
            if newest_provider_content_id is None and page.provider_content_ids:
                newest_provider_content_id = page.provider_content_ids[0]
            known += page.provider_content_ids.count(state.latest_known_provider_content_id)
            cursor = page.next_cursor
            if known or cursor is None:
                await workflow.execute_activity(
                    COMPLETE_CONTENT_SYNC_STATE_ACTIVITY,
                    CompleteContentSyncStateInput(
                        social_account_id=data.social_account_id,
                        latest_known_provider_content_id=newest_provider_content_id,
                        pages_processed=pages,
                        created_count=created,
                        updated_count=updated,
                    ),
                    start_to_close_timeout=timedelta(seconds=30),
                )
                return _result(data, pages, created, updated, known, bool(known), False, True)
        return _result(data, pages, created, updated, known, False, True, False)


def _result(
    data: IncrementalSocialAccountContentSyncWorkflowInput,
    pages: int,
    created: int,
    updated: int,
    known: int,
    reached: bool,
    truncated: bool,
    state_updated: bool,
) -> IncrementalSocialAccountContentSyncWorkflowResult:
    return IncrementalSocialAccountContentSyncWorkflowResult(
        social_account_id=data.social_account_id,
        pages_processed=pages,
        created_count=created,
        updated_count=updated,
        skipped_count=0,
        known_items_seen=known,
        reached_previous_boundary=reached,
        truncated_by_max_pages=truncated,
        reconciliation_state_updated=state_updated,
        completed_at=workflow.now().isoformat(),
    )
