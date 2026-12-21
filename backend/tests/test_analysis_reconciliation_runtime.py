"""Dispatcher reconciliation survives failure and propagates shutdown cancellation."""

import asyncio
from typing import cast
from unittest.mock import AsyncMock

import pytest

from app.infrastructure.persistence.analysis_reconciliation import (
    AnalysisExecutionReconciler,
    run_analysis_reconciliation,
)


@pytest.mark.asyncio
async def test_runtime_cadence_failure_and_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    reconcile = AsyncMock(side_effect=[RuntimeError("Synthetic database outage"), 0])
    runtime = cast(AnalysisExecutionReconciler, AsyncMock(reconcile=reconcile))
    sleeping, hold = asyncio.Event(), asyncio.Event()
    delays: list[float] = []

    async def cadence(delay: float) -> None:
        delays.append(delay)
        if len(delays) == 2:
            sleeping.set()
            await hold.wait()

    monkeypatch.setattr(
        "app.infrastructure.persistence.analysis_reconciliation.asyncio.sleep", cadence
    )
    task = asyncio.create_task(run_analysis_reconciliation(runtime))
    try:
        await asyncio.wait_for(sleeping.wait(), 1)
        assert reconcile.await_count == 2 and delays == [60, 60]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
