"""Production candidate SQL on 200k rows, locks and exact policy boundaries."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.dialects import postgresql
from temporalio.client import Client, WorkflowExecutionStatus

from app.content.models import ContentMediaAsset
from app.infrastructure.persistence.analysis_execution import AnalysisExecution
from app.infrastructure.persistence.analysis_reconciliation import (
    AnalysisExecutionReconciler,
    reconciliation_candidates,
)
from test_analysis_reconciliation_integration import Remote
from test_creator_workspace_integration import imported_context
from test_creator_workspace_integration import mock_mode as mock_mode
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def population(db: MigrationDatabase, count: int, scenario: str, now: datetime) -> None:
    await imported_context(db)
    async with db.sessions.begin() as session:
        asset = await session.scalar(select(ContentMediaAsset.id).limit(1))
        await session.execute(
            text(
                "INSERT INTO analysis_executions "
                "(execution_key, asset_id, source_revision, stage, state, started_at, checked_at) "
                "SELECT 'run:' || md5(g::text)::uuid::text, :asset, 1, 'acquisition', 'running', "
                "CAST(:now AS timestamptz) - interval '3 minutes', "
                "CASE WHEN :scenario = 'eligible' OR (:scenario = 'sparse' AND g % 1000 = 0) "
                "THEN CAST(:now AS timestamptz) - interval '2 minutes' "
                "ELSE CAST(:now AS timestamptz) END FROM generate_series(1, :count) g"
            ),
            {"asset": asset, "now": now, "scenario": scenario, "count": count},
        )
        await session.execute(text("ANALYZE analysis_executions"))


def nodes(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [plan, *(node for child in plan.get("Plans", []) for node in nodes(child))]


@pytest.mark.parametrize("generic", [False, True], ids=["custom", "generic"])
@pytest.mark.parametrize("scenario,expected", [("recent", 0), ("eligible", 50), ("sparse", 50)])
async def test_200k_candidate_plan(
    isolated_migration_db: MigrationDatabase, scenario: str, expected: int, generic: bool
) -> None:
    db = isolated_migration_db
    now = datetime(2026, 10, 2, 12, tzinfo=UTC)
    await population(db, 200_000, scenario, now)
    async with db.sessions.begin() as session:
        # A small work_mem would expose any accidental population-wide sort spill.
        await session.execute(text("SET LOCAL work_mem = '1MB'"))
        if generic:
            query = reconciliation_candidates(now).compile(
                dialect=postgresql.dialect(paramstyle="numeric_dollar")
            )
            assert query.positiontup is not None
            assert [query.params[key] for key in query.positiontup] == [
                now.replace(tzinfo=None),
                50,
            ]
            await session.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
            await session.execute(
                text(f"PREPARE reconciliation_probe(timestamp, integer) AS {query}")
            )
            explain_sql = "EXECUTE reconciliation_probe(TIMESTAMP '2026-10-02 12:00:00', 50)"
        else:
            query = reconciliation_candidates(now).compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
            explain_sql = str(query)
        result = await session.scalar(
            text(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {explain_sql}")
        )
    plan = cast(list[dict[str, Any]], result)[0]["Plan"]
    steps = nodes(plan)
    assert plan["Actual Rows"] == expected
    assert not any(step["Node Type"] in {"Seq Scan", "Sort", "Incremental Sort"} for step in steps)
    scans = [step for step in steps if step.get("Relation Name") == "analysis_executions"]
    assert len(scans) == 1
    scan = scans[0]
    assert scan["Node Type"] == "Index Scan"
    assert scan["Index Name"] == "analysis_execution_reconciliation_due"
    assert "Index Cond" in scan
    assert scan["Actual Rows"] <= 50
    assert scan.get("Rows Removed by Filter", 0) == 0
    assert scan.get("Actual Loops", 1) == 1
    assert all(
        step.get("Temp Read Blocks", 0) == step.get("Temp Written Blocks", 0) == 0 for step in steps
    )
    # Buffers also guard against silently traversing the full index behind a LIMIT.
    assert scan.get("Shared Hit Blocks", 0) + scan.get("Shared Read Blocks", 0) < 500
    print(f"200k {scenario} generic={generic}: " + json.dumps(plan, sort_keys=True))


async def test_freshness_and_recheck_boundaries(isolated_migration_db: MigrationDatabase) -> None:
    db = isolated_migration_db
    now = datetime(2026, 10, 2, 12, tzinfo=UTC)
    await imported_context(db)
    async with db.sessions.begin() as session:
        asset = await session.scalar(select(ContentMediaAsset.id).limit(1))
        for label, offset in [("before", -1), ("exact", 0), ("after", 1)]:
            session.add(
                AnalysisExecution(
                    execution_key=f"fresh-{label}",
                    asset_id=asset,
                    source_revision=1,
                    stage="acquisition",
                    state="running",
                    started_at=now - timedelta(minutes=2) + timedelta(microseconds=offset),
                )
            )
            session.add(
                AnalysisExecution(
                    execution_key=f"checked-{label}",
                    asset_id=asset,
                    source_revision=1,
                    stage="acquisition",
                    state="running",
                    started_at=now - timedelta(minutes=3),
                    checked_at=now - timedelta(minutes=1) + timedelta(microseconds=offset),
                )
            )
    async with db.sessions.begin() as session:
        # Non-UTC session time cannot change the fixed-duration windows.
        await session.execute(text("SET LOCAL TIME ZONE 'America/New_York'"))
        selected = list((await session.scalars(reconciliation_candidates(now))).all())
    assert {row.execution_key for row in selected} == {
        "fresh-before",
        "fresh-exact",
        "checked-before",
        "checked-exact",
    }


@pytest.mark.parametrize(
    "status", [WorkflowExecutionStatus.RUNNING, WorkflowExecutionStatus.TIMED_OUT]
)
async def test_skip_locked_and_concurrent_reconcilers(
    isolated_migration_db: MigrationDatabase,
    status: WorkflowExecutionStatus,
) -> None:
    db = isolated_migration_db
    # Past relative to database time, with equal eligibility timestamps to exercise tie-breaking.
    await population(db, 123, "eligible", datetime(2020, 1, 1, tzinfo=UTC))
    first, second = Remote(status), Remote(status)
    async with db.sessions.begin() as held:
        now = await held.scalar(select(text("clock_timestamp()")))
        assert now is not None
        locked = list((await held.scalars(reconciliation_candidates(now, 10))).all())
        assert len(locked) == 10
        # Both reconcilers must bypass these held row locks without a convoy.
        transitions = await asyncio.wait_for(
            asyncio.gather(
                AnalysisExecutionReconciler(cast(Client, first), db.sessions).reconcile(),
                AnalysisExecutionReconciler(cast(Client, second), db.sessions).reconcile(),
            ),
            timeout=10,
        )
        assert sum(transitions) == (100 if status == WorkflowExecutionStatus.TIMED_OUT else 0)
        assert len(first.calls) == len(second.calls) == 50
        assert not set(first.calls) & set(second.calls)
        assert not {f"{workflow}:{run}" for workflow, run in first.calls + second.calls} & {
            row.execution_key for row in locked
        }
    third = Remote(status)
    assert await AnalysisExecutionReconciler(cast(Client, third), db.sessions).reconcile() == (
        23 if status == WorkflowExecutionStatus.TIMED_OUT else 0
    )
    all_calls = first.calls + second.calls + third.calls
    assert len(third.calls) == 23 and len(set(all_calls)) == 123
    assert await AnalysisExecutionReconciler(cast(Client, third), db.sessions).reconcile() == 0
    assert len(third.calls) == 23  # Nonterminal responses are postponed, including after restart.


async def test_index_migration_preserves_observations(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from alembic import command

    db = isolated_migration_db
    await population(db, 3, "eligible", datetime(2020, 1, 1, tzinfo=UTC))
    async with db.sessions() as session:
        before = (
            await session.execute(
                text(
                    "SELECT execution_key, asset_id, source_revision, stage, state, "
                    "started_at, finished_at, checked_at "
                    "FROM analysis_executions ORDER BY execution_key"
                )
            )
        ).all()
    from historical_migration_copy import historical_copy

    async with historical_copy(db, "0045") as historical:
        with migration_url(historical.url):
            command.downgrade(alembic_config(), "0044_analysis_reconciliation")
            command.upgrade(alembic_config(), "0045")
        async with historical.sessions() as session:
            after = (
                await session.execute(
                    text(
                        "SELECT execution_key, asset_id, source_revision, stage, state, "
                        "started_at, finished_at, checked_at "
                        "FROM analysis_executions ORDER BY execution_key"
                    )
                )
            ).all()
    assert before == after


async def test_rpc_concurrency_and_cancellation(isolated_migration_db: MigrationDatabase) -> None:
    db = isolated_migration_db
    await population(db, 50, "eligible", datetime(2020, 1, 1, tzinfo=UTC))
    remote = Remote(WorkflowExecutionStatus.RUNNING)
    five_entered, hold = asyncio.Event(), asyncio.Event()
    active = 0

    async def blocked_lookup() -> None:
        nonlocal active
        active += 1
        if active == 5:
            five_entered.set()
        try:
            await hold.wait()
        finally:
            active -= 1

    remote.before_return = blocked_lookup
    task = asyncio.create_task(
        AnalysisExecutionReconciler(cast(Client, remote), db.sessions).reconcile()
    )
    try:
        await asyncio.wait_for(five_entered.wait(), 10)
        assert active == len(remote.calls) == 5
        # Claim transaction has committed before RPCs: another database session can write.
        async with db.sessions.begin() as session:
            await session.execute(text("SET LOCAL lock_timeout = '1s'"))
            await session.execute(text("UPDATE analysis_executions SET stage = stage"))
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert active == 0
    async with db.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AnalysisExecution)
                .where(AnalysisExecution.checked_at.is_not(None))
            )
            == 50
        )
    # Cancellation preserves the claim's recheck throttle, without inventing failures.
    assert await AnalysisExecutionReconciler(cast(Client, remote), db.sessions).reconcile() == 0
    assert len(remote.calls) == 5
