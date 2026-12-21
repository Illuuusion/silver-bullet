"""Dedicated metadata-only workflow. Never registered with media workers/dispatchers."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy


@workflow.defn
class YouTubeTrendsWorkflow:
    @workflow.run
    async def run(self, payload: dict[str, str]) -> str:
        return await workflow.execute_activity(
            "collect_youtube_trends",
            payload,
            result_type=str,
            start_to_close_timeout=timedelta(minutes=10),
            retry_policy=RetryPolicy(maximum_attempts=2, initial_interval=timedelta(seconds=30)),
        )
