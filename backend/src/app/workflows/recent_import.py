"""Replay-safe bounded first-import orchestration; history contains only IDs and counters."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError


@dataclass(frozen=True, kw_only=True)
class RecentImportInput:
    import_id: UUID
    failure_kind: str | None = None
    page_offset: int = 0


@dataclass(frozen=True, kw_only=True)
class RecentImportPageInput:
    import_id: UUID
    page_number: int


@dataclass(frozen=True, kw_only=True)
class ImportCheckpoint:
    pages: int
    full_history: bool
    state: str


@workflow.defn
class RecentContentImportWorkflow:
    @workflow.run
    async def run(self, data: RecentImportInput) -> None:
        hardened = workflow.patched("instagram-import-hardening-v1")
        try:
            full_history = False
            start = 0
            if workflow.patched("catalog-full-history-v1"):
                checkpoint = await workflow.execute_activity(
                    "recent_import_checkpoint",
                    data,
                    result_type=ImportCheckpoint,
                    start_to_close_timeout=timedelta(seconds=30),
                    schedule_to_close_timeout=timedelta(minutes=2),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                if checkpoint.state != "importing":
                    return
                # Preserve expected page numbers across activity replay/continue-as-new.
                start = max(data.page_offset, checkpoint.pages)
                full_history = checkpoint.full_history
            for page_number in range(start, start + (20 if full_history else 10)):
                state = await workflow.execute_activity(
                    "import_recent_content_page",
                    RecentImportPageInput(import_id=data.import_id, page_number=page_number),
                    result_type=str,
                    start_to_close_timeout=timedelta(minutes=8 if hardened else 1),
                    schedule_to_close_timeout=timedelta(minutes=25 if hardened else 5),
                    retry_policy=RetryPolicy(
                        initial_interval=timedelta(seconds=2 if hardened else 1),
                        backoff_coefficient=2,
                        maximum_interval=timedelta(seconds=30) if hardened else None,
                        maximum_attempts=3,
                        non_retryable_error_types=["ImportPermanentError"],
                    ),
                )
                if state != "importing":
                    return
                if full_history:
                    await workflow.sleep(timedelta(seconds=2))
            if full_history:
                workflow.continue_as_new(
                    RecentImportInput(import_id=data.import_id, page_offset=start + 20)
                )
        except ActivityError as error:
            cause = error.cause
            kind = (
                cause.details[0] if isinstance(cause, ApplicationError) and cause.details else None
            )
            failure = (
                kind
                if kind in {"timeout", "network_failure", "rate_limited", "provider_unavailable"}
                else "temporarily_unavailable"
            )
            await workflow.execute_activity(
                "fail_recent_content_import",
                RecentImportInput(import_id=data.import_id, failure_kind=failure)
                if hardened
                else data,
                start_to_close_timeout=timedelta(seconds=30),
            )
