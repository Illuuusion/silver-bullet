"""Deterministic test workflow that deliberately omits terminal observation writes."""

from datetime import timedelta
from uuid import UUID

from temporalio import workflow
from temporalio.exceptions import ApplicationError

from app.workflows.analysis_status import AnalysisStatusInput


@workflow.defn
class UnobservedTerminalWorkflow:
    @workflow.run
    async def run(self, asset_id: UUID, mode: str) -> None:
        info = workflow.info()
        await workflow.execute_activity(
            "record_analysis_execution",
            AnalysisStatusInput(
                f"{info.workflow_id}:{info.run_id}", asset_id, "acquisition", "running", 1
            ),
            start_to_close_timeout=timedelta(seconds=10),
        )
        if mode == "failed":
            raise ApplicationError("Synthetic workflow failure", non_retryable=True)
        if mode != "completed":
            await workflow.sleep(timedelta(days=1))
