"""Force acceptance against an execution holding the Decision lock on PostgreSQL."""

import asyncio
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Result
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import Executable

from app.decision.outcome import DispositionStatus
from app.infrastructure.persistence.decision_outcomes import DecisionOutcomeService
from test_decision_outcome_integration import _seed  # pyright: ignore[reportPrivateUsage]
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_execution_vs_accept_lock_order(isolated_migration_db: MigrationDatabase):
    db = isolated_migration_db
    creator, account, decision, _ = await _seed(db)
    await DecisionOutcomeService(db.sessions).record_disposition(
        decision, creator, account, DispositionStatus.ACCEPTED
    )
    decision_locked = asyncio.Event()
    acceptance_started = asyncio.Event()
    execution_pid: int | None = None

    class ExecutionSession(AsyncSession):
        async def execute(self, statement: Executable, *args: Any, **kwargs: Any) -> Result[Any]:
            nonlocal execution_pid
            result = await super().execute(statement, *args, **kwargs)
            if str(statement).startswith("SELECT decision_id FROM decisions"):
                execution_pid = await self.scalar(text("SELECT pg_backend_pid()"))
                decision_locked.set()
                await asyncio.wait_for(acceptance_started.wait(), 5)
                async with db.sessions() as observer:
                    for _ in range(500):
                        blocked = await observer.scalar(
                            text(
                                "SELECT EXISTS(SELECT 1 FROM pg_stat_activity "
                                "WHERE :pid = ANY(pg_blocking_pids(pid)))"
                            ),
                            {"pid": execution_pid},
                        )
                        if blocked:
                            break
                        await asyncio.sleep(0.01)
                    else:
                        raise AssertionError("acceptance did not reach the lock barrier")
            return result

    execution_service = DecisionOutcomeService(
        async_sessionmaker(db.engine, class_=ExecutionSession, expire_on_commit=False)
    )

    async def accept():
        await decision_locked.wait()
        acceptance_started.set()
        service = DecisionOutcomeService(db.sessions)
        await service.record_disposition(decision, creator, account, DispositionStatus.ACCEPTED)
        return await service.create_execution(decision, creator, account)

    executions = await asyncio.wait_for(
        asyncio.gather(execution_service.create_execution(decision, creator, account), accept()), 15
    )
    assert executions[0] == executions[1]
    assert len({trial.trial_id for trial in executions[0].trials}) == executions[0].trial_count


async def test_different_creators_accept_independently(isolated_migration_db: MigrationDatabase):
    db = isolated_migration_db
    first_creator, first_account, first_decision, _ = await _seed(db)
    second_creator, second_account, second_decision, _ = await _seed(db)
    service = DecisionOutcomeService(db.sessions)

    async def accept(creator: UUID, account: UUID, decision: UUID):
        await service.record_disposition(decision, creator, account, DispositionStatus.ACCEPTED)
        return await service.create_execution(decision, creator, account)

    async with db.sessions.begin() as blocker:
        await blocker.execute(
            text("SELECT id FROM creators WHERE id = :id FOR UPDATE"), {"id": first_creator}
        )
        first = asyncio.create_task(accept(first_creator, first_account, first_decision))
        try:
            second = await asyncio.wait_for(
                accept(second_creator, second_account, second_decision), 5
            )
            assert second.creator_id == second_creator
            assert not first.done()
        finally:
            await blocker.commit()
            first_result = await asyncio.wait_for(first, 5)
    assert first_result.creator_id == first_creator
    assert {t.trial_id for t in first_result.trials}.isdisjoint(t.trial_id for t in second.trials)


async def test_accept_fences_refresh_during_inference(isolated_migration_db: MigrationDatabase):
    from app.decision.refresh import DecisionRefreshInput, StaleDecisionRefresh
    from app.infrastructure.persistence.decision_refresh import DispatchDecisionRefresh
    from test_decision_refresh_integration import (
        DeterministicProvider,
        assembled,
        decisions,
        history,
        metric,
        refresh_dispatcher,
    )

    db = isolated_migration_db
    actor, account, _, item = await assembled(db)
    await history(db, account, item)
    await metric(db, item)
    original_provider = DeterministicProvider(db)
    assert await refresh_dispatcher(db, original_provider).dispatch_once()
    (original,) = await decisions(db)
    provider = DeterministicProvider(db)
    provider.producer = provider.producer.model_copy(update={"runtime": "fixture-concurrent"})
    provider.release = asyncio.Event()
    refresh = asyncio.create_task(
        DispatchDecisionRefresh(db.sessions, provider).start(
            DecisionRefreshInput(account_id=account)
        )
    )
    try:
        await asyncio.wait_for(provider.entered.wait(), 10)
        service = DecisionOutcomeService(db.sessions)
        await service.record_disposition(
            original.decision_id, actor.creator_id, account, DispositionStatus.ACCEPTED
        )
        execution = await service.create_execution(original.decision_id, actor.creator_id, account)
    finally:
        provider.release.set()
    with pytest.raises(StaleDecisionRefresh, match="active"):
        await asyncio.wait_for(refresh, 10)
    assert [d.decision_id for d in await decisions(db)] == [original.decision_id]
    repeated = await service.create_execution(original.decision_id, actor.creator_id, account)
    assert repeated == execution
