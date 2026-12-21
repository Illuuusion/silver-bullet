"""Generation-scoped maintenance; history carries only canonical IDs and outcomes."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from temporalio import workflow
from temporalio.common import RetryPolicy

REFRESH_REQUESTED = "social.credential_refresh.requested"


@dataclass(frozen=True, kw_only=True)
class CredentialRefreshInput:
    connection_id: UUID
    owner_id: UUID
    generation: int
    # Explicit operator recovery bypasses proactive timing, never provider eligibility.
    provider_age_only: bool = False


@dataclass(frozen=True)
class CredentialRefreshResult:
    state: str
    retry_after_seconds: float | None = None


def credential_refresh_workflow_id(data: CredentialRefreshInput) -> str:
    return f"credential-refresh:{data.connection_id}:{data.generation}"


@workflow.defn
class CredentialRefreshWorkflow:
    @workflow.run
    async def run(self, data: CredentialRefreshInput) -> str:
        while True:
            result = await workflow.execute_activity(
                "refresh_instagram_credential",
                data,
                result_type=CredentialRefreshResult,
                start_to_close_timeout=timedelta(seconds=75),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(hours=6), maximum_interval=timedelta(hours=6)
                ),
            )
            if result.retry_after_seconds is None:
                return result.state
            await workflow.sleep(timedelta(seconds=result.retry_after_seconds))
