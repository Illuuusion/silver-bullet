"""Deterministic Studio job workflow; history carries only canonical job IDs."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

STUDIO_QUEUE = "creator-studio-local"


@dataclass(frozen=True, kw_only=True)
class StudioInput:
    job_id: UUID


@workflow.defn
class CreatorStudioWorkflow:
    @workflow.run
    async def run(self, data: StudioInput) -> None:
        try:
            for _ in range(60):
                state = await workflow.execute_activity(
                    "execute_studio_job",
                    data,
                    result_type=str,
                    start_to_close_timeout=timedelta(minutes=15),
                    heartbeat_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
                if state != "waiting_for_media":
                    return
                await workflow.sleep(timedelta(seconds=20))
        except ActivityError:
            pass
        await workflow.execute_activity(
            "fail_studio_job",
            data,
            start_to_close_timeout=timedelta(seconds=30),
        )
