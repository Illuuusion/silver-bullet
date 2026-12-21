"""Credential preparation: history contains canonical identity and safe outcomes only."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from temporalio import workflow
from temporalio.common import RetryPolicy

UPGRADE_REQUESTED = "social.credential_upgrade.requested"


@dataclass(frozen=True, kw_only=True)
class CredentialUpgradeInput:
    connection_id: UUID
    owner_id: UUID
    generation: int


def credential_upgrade_workflow_id(data: CredentialUpgradeInput) -> str:
    return f"credential-upgrade:{data.connection_id}:{data.generation}"


@workflow.defn
class CredentialUpgradeWorkflow:
    @workflow.run
    async def run(self, data: CredentialUpgradeInput) -> str:
        while True:
            outcome = await workflow.execute_activity(
                "upgrade_instagram_credential",
                data,
                result_type=str,
                start_to_close_timeout=timedelta(seconds=75),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=30), maximum_interval=timedelta(minutes=5)
                ),
            )
            if outcome not in {"upgrade_retry", "upgrading"}:
                return outcome
            await workflow.sleep(timedelta(seconds=30))
