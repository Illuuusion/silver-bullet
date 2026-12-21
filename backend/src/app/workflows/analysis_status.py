"""Replay-safe observations around existing orchestration, never media side effects."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from temporalio import workflow
from temporalio.exceptions import ActivityError, ApplicationError, TimeoutError

from app.content.analysis_retry import AnalysisFailure


@dataclass(frozen=True)
class AnalysisStatusInput:
    execution_key: str
    asset_id: UUID
    stage: str
    state: str
    source_revision: int | None = None
    generation: int = 0
    failure_category: str | None = None
    source_sha256: str | None = None


def attempt_workflow_id(base: str, generation: int) -> str:
    return f"{base}:retry{generation}" if generation else base


def classify_analysis_failure(error: BaseException) -> AnalysisFailure:
    """Temporal structured causes only; never exception messages or raw details."""
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, TimeoutError):
            return AnalysisFailure.TIMEOUT
        if isinstance(cause, ApplicationError):
            if cause.type in {"StaleMediaReferenceError", "MediaAnalysisSourceChangedError"}:
                return AnalysisFailure.STALE
            if cause.type == "UnsafeMediaUrlError":
                return AnalysisFailure.SECURITY
            if cause.non_retryable:
                return AnalysisFailure.INVALID
        cause = cause.__cause__
    return AnalysisFailure.TRANSIENT


@asynccontextmanager
async def analysis_execution(
    asset_id: UUID,
    stage: str,
    source_revision: int | None = None,
    *,
    generation: int = 0,
    source_sha256: str | None = None,
) -> AsyncGenerator[None]:
    enabled = workflow.patched("analysis-execution-status-v1")
    info = workflow.info()

    async def record(state: str, failure: AnalysisFailure | None = None) -> None:
        await workflow.execute_activity(
            "record_analysis_execution",
            AnalysisStatusInput(
                f"{info.workflow_id}:{info.run_id}",
                asset_id,
                stage,
                state,
                source_revision,
                generation,
                failure,
                source_sha256,
            ),
            start_to_close_timeout=timedelta(seconds=30),
        )

    if enabled:
        await record("running")
    try:
        yield
    except asyncio.CancelledError:
        if enabled:
            await asyncio.shield(record("failed", AnalysisFailure.CANCELED))
        raise
    except ActivityError as error:
        if enabled:
            await record("failed", classify_analysis_failure(error))
        raise
    else:
        if enabled:
            await record("completed")
