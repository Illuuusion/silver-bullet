"""Bounded background correction of executions terminated outside workflow code."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import DateTime, Select, func, literal_column, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.client import Client, WorkflowExecutionStatus

from app.content.analysis_retry import AnalysisFailure
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.analysis_execution import (
    RECONCILIATION_DUE_SQL,
    AnalysisExecution,
)

logger = logging.getLogger(__name__)
TERMINAL_STATES = {
    WorkflowExecutionStatus.COMPLETED: "completed",
    WorkflowExecutionStatus.FAILED: "failed",
    WorkflowExecutionStatus.TIMED_OUT: "failed",
    WorkflowExecutionStatus.CANCELED: "failed",
    WorkflowExecutionStatus.TERMINATED: "failed",
    # The old run ended; a continued run owns its own observation.
    WorkflowExecutionStatus.CONTINUED_AS_NEW: "completed",
}


def reconciliation_candidates(
    db_now: datetime, batch_size: int = 50
) -> Select[tuple[AnalysisExecution]]:
    """Range scan the partial due-time index in deterministic claim order."""
    if not 1 <= batch_size <= 50:
        raise ValueError("Invalid reconciliation bounds")
    due = literal_column(RECONCILIATION_DUE_SQL, type_=DateTime())
    return (
        select(AnalysisExecution)
        .where(
            # Literal policy discriminator lets generic prepared plans prove the
            # partial index predicate too; only the clock and batch are parameters.
            AnalysisExecution.state == literal_column("'running'"),
            due <= db_now.astimezone(UTC).replace(tzinfo=None),
        )
        .order_by(due, AnalysisExecution.execution_key)
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )


class AnalysisExecutionReconciler:
    def __init__(
        self,
        client: Client,
        sessions: async_sessionmaker[AsyncSession] = SessionLocal,
        *,
        batch_size: int = 50,
    ) -> None:
        if not 1 <= batch_size <= 50:
            raise ValueError("Invalid reconciliation bounds")
        self._client, self._sessions = client, sessions
        self._batch_size = batch_size

    async def reconcile(self) -> int:
        # Claim a bounded batch, release locks before RPCs. Persisting the check
        # clock prevents hot rows/outages starving other runs, including after restart.
        async with self._sessions.begin() as session:
            checked_at = await session.scalar(select(func.clock_timestamp()))
            assert checked_at is not None
            rows = list(
                (
                    await session.scalars(reconciliation_candidates(checked_at, self._batch_size))
                ).all()
            )
            candidates = [(row.execution_key, row.asset_id, row.source_revision) for row in rows]
            for row in rows:
                row.checked_at = checked_at

        async def check(candidate: tuple[str, UUID, int]) -> int:
            key, asset_id, revision = candidate
            workflow_id, separator, run_id = key.rpartition(":")
            try:
                UUID(run_id)
            except ValueError:
                return 0  # Explicit synthetic fixture observations have no Temporal run.
            if not separator or not workflow_id:
                return 0
            try:
                description = await self._client.get_workflow_handle(
                    workflow_id, run_id=run_id
                ).describe(rpc_timeout=timedelta(seconds=5))
            except Exception:
                # Includes unavailable/not-found: absence is never proof of failure.
                logger.warning("Analysis execution reconciliation lookup unavailable")
                return 0
            state = (
                TERMINAL_STATES.get(description.status) if description.status is not None else None
            )
            if state is None or description.status is None:
                return 0
            async with self._sessions.begin() as session:
                result = await session.execute(
                    update(AnalysisExecution)
                    .where(
                        AnalysisExecution.execution_key == key,
                        AnalysisExecution.asset_id == asset_id,
                        AnalysisExecution.source_revision == revision,
                        AnalysisExecution.state == "running",
                    )
                    .values(
                        state=state,
                        finished_at=func.clock_timestamp(),
                        failure_category={
                            WorkflowExecutionStatus.TIMED_OUT: AnalysisFailure.TIMEOUT,
                            WorkflowExecutionStatus.CANCELED: AnalysisFailure.CANCELED,
                            WorkflowExecutionStatus.TERMINATED: AnalysisFailure.TERMINATED,
                            WorkflowExecutionStatus.FAILED: AnalysisFailure.UNKNOWN,
                        }.get(description.status),
                    )
                    .returning(AnalysisExecution.execution_key)
                )
                return int(result.scalar_one_or_none() is not None)

        # Five independent RPCs at most; no per-row tight polling.
        semaphore = asyncio.Semaphore(5)

        async def bounded(candidate: tuple[str, UUID, int]) -> int:
            async with semaphore:
                return await check(candidate)

        return sum(await asyncio.gather(*(bounded(candidate) for candidate in candidates)))


async def run_analysis_reconciliation(reconciler: AnalysisExecutionReconciler) -> None:
    while True:
        try:
            await reconciler.reconcile()
        except Exception:
            logger.warning("Analysis execution reconciliation temporarily unavailable")
        await asyncio.sleep(60)
