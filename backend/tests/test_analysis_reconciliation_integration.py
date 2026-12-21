"""Real PostgreSQL reconciliation selection, fencing and artifact authority."""

from collections.abc import Awaitable, Callable
from datetime import timedelta
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text, update
from temporalio.client import Client, WorkflowExecutionStatus

from app.content.models import ContentMediaAsset
from app.dev.workspace_fixture import transition_fixture
from app.infrastructure.persistence.analysis_execution import AnalysisExecution
from app.infrastructure.persistence.analysis_reconciliation import AnalysisExecutionReconciler
from app.workflows.analysis_status import AnalysisStatusInput
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from test_creator_workspace_integration import imported_context, reader
from test_creator_workspace_integration import mock_mode as mock_mode
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class Remote:
    def __init__(self, status: WorkflowExecutionStatus = WorkflowExecutionStatus.TIMED_OUT):
        self.status = status
        self.calls: list[tuple[str, str | None]] = []
        self.unavailable = False
        self.before_return: Callable[[], Awaitable[None]] | None = None

    def get_workflow_handle(self, workflow_id: str, *, run_id: str | None = None):
        self.calls.append((workflow_id, run_id))
        return self

    async def describe(self, *, rpc_timeout: timedelta):
        assert rpc_timeout == timedelta(seconds=5)
        if self.unavailable:
            raise RuntimeError("Synthetic outage")
        if self.before_return:
            await self.before_return()
        return SimpleNamespace(status=self.status)


async def running(db: MigrationDatabase):
    actor, account = await imported_context(db)
    async with db.sessions() as session:
        asset = await session.scalar(select(ContentMediaAsset).limit(1))
    assert asset
    data = AnalysisStatusInput(f"test:workflow:{uuid4()}", asset.id, "acquisition", "running", 1)
    await AnalysisStatusActivities(db.sessions).record_analysis_execution(data)
    return actor, account, data


async def age(db: MigrationDatabase) -> None:
    async with db.sessions.begin() as session:
        await session.execute(
            update(AnalysisExecution).values(
                started_at=func.clock_timestamp() - text("interval '3 minutes'"), checked_at=None
            )
        )


@pytest.mark.parametrize(
    "status,expected",
    [
        (WorkflowExecutionStatus.COMPLETED, "completed"),
        (WorkflowExecutionStatus.FAILED, "failed"),
        (WorkflowExecutionStatus.TIMED_OUT, "failed"),
        (WorkflowExecutionStatus.CANCELED, "failed"),
        (WorkflowExecutionStatus.TERMINATED, "failed"),
        (WorkflowExecutionStatus.RUNNING, "running"),
        (WorkflowExecutionStatus.CONTINUED_AS_NEW, "completed"),
    ],
)
async def test_bounded_terminal_mapping_and_restart(
    isolated_migration_db: MigrationDatabase, status: WorkflowExecutionStatus, expected: str
) -> None:
    db = isolated_migration_db
    actor, _, data = await running(db)
    remote = Remote(status)
    reconciler = AnalysisExecutionReconciler(cast(Client, remote), db.sessions)
    assert await reconciler.reconcile() == 0 and not remote.calls  # Fresh rows excluded.
    await age(db)
    assert await reconciler.reconcile() == int(expected != "running")
    assert remote.calls == [("test:workflow", data.execution_key.rpartition(":")[2])]
    async with db.sessions() as session:
        row = await session.get(AnalysisExecution, data.execution_key)
        assert row and row.state == expected and row.checked_at
    projection = await reader(db).execute(actor)
    assert projection.analysis.completed_count == 0  # Temporal completion is not an artifact.
    if expected != "running":
        assert projection.analysis.running_count == 0 and projection.poll_after_seconds == 10
        # The other three imported items are still genuinely queued.
    # A new runtime instance needs no registry and cannot repeat/regress the transition.
    assert await AnalysisExecutionReconciler(cast(Client, remote), db.sessions).reconcile() == 0
    assert len(remote.calls) == 1


async def test_outage_fairness_fences_and_artifact_wins(isolated_migration_db: MigrationDatabase):
    db = isolated_migration_db
    actor, account, data = await running(db)
    await age(db)
    remote = Remote()
    remote.unavailable = True
    reconciler = AnalysisExecutionReconciler(cast(Client, remote), db.sessions, batch_size=1)
    assert await reconciler.reconcile() == 0
    assert (await reader(db).execute(actor)).analysis.running_count == 1
    assert await reconciler.reconcile() == 0 and len(remote.calls) == 1
    remote.unavailable = False
    await age(db)

    async def supersede():
        # Race: newer run and source appear while the old run is being described.
        async with db.sessions.begin() as session:
            await session.execute(
                update(ContentMediaAsset)
                .where(ContentMediaAsset.id == data.asset_id)
                .values(source_revision=2)
            )
        await AnalysisStatusActivities(db.sessions).record_analysis_execution(
            AnalysisStatusInput(f"new:{uuid4()}", data.asset_id, "acquisition", "running", 2)
        )

    remote.before_return = supersede
    assert await reconciler.reconcile() == 1
    projection = await reader(db).execute(actor)
    assert projection.analysis.failed_count == 0 and projection.analysis.running_count == 1
    async with db.sessions() as session:
        rows = (await session.scalars(select(AnalysisExecution))).all()
        assert len(rows) == 2 and {row.state for row in rows} == {"running", "failed"}
    await transition_fixture(account, "completed", sessions=db.sessions)
    assert (await reader(db).execute(actor)).analysis.completed_count == 4


async def test_newer_same_source_run_is_not_overwritten(isolated_migration_db: MigrationDatabase):
    db = isolated_migration_db
    actor, _, data = await running(db)
    await age(db)
    remote = Remote()

    async def supersede():
        await AnalysisStatusActivities(db.sessions).record_analysis_execution(
            AnalysisStatusInput(f"new:{uuid4()}", data.asset_id, "acquisition", "running", 1)
        )

    remote.before_return = supersede
    assert await AnalysisExecutionReconciler(cast(Client, remote), db.sessions).reconcile() == 1
    projection = await reader(db).execute(actor)
    assert projection.analysis.running_count == 1 and projection.analysis.failed_count == 0


async def test_batch_limit_check_clock_fairness_and_index(isolated_migration_db: MigrationDatabase):
    db = isolated_migration_db
    await imported_context(db)
    async with db.sessions() as session:
        assets = list((await session.scalars(select(ContentMediaAsset.id).limit(3))).all())
        index = await session.scalar(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE indexname = 'analysis_execution_reconciliation_due'"
            )
        )
    assert index and "GREATEST" in index and "execution_key" in index and "running" in index
    for asset in assets:
        await AnalysisStatusActivities(db.sessions).record_analysis_execution(
            AnalysisStatusInput(f"run:{uuid4()}", asset, "acquisition", "running", 1)
        )
    await age(db)
    remote = Remote(WorkflowExecutionStatus.RUNNING)
    assert (
        await AnalysisExecutionReconciler(
            cast(Client, remote), db.sessions, batch_size=2
        ).reconcile()
        == 0
    )
    assert len(remote.calls) == 2
    assert (
        await AnalysisExecutionReconciler(
            cast(Client, remote), db.sessions, batch_size=2
        ).reconcile()
        == 0
    )
    assert len(remote.calls) == 3 and len(set(remote.calls)) == 3


async def test_current_artifact_wins_over_terminal_failure(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    actor, account, data = await running(db)
    await age(db)
    assert await AnalysisExecutionReconciler(cast(Client, Remote()), db.sessions).reconcile() == 1
    await transition_fixture(account, "completed", sessions=db.sessions)
    await AnalysisStatusActivities(db.sessions).record_analysis_execution(
        AnalysisStatusInput(f"optional:{uuid4()}", data.asset_id, "audio", "failed", 1)
    )
    projection = await reader(db).execute(actor)
    assert projection.analysis.completed_count == 4 and projection.analysis.failed_count == 0
    assert projection.state == "analysis_complete" and projection.poll_after_seconds == 10
    assert projection.results.decision_preparing
    # Stage 16F intentionally extends polling only for persisted due refresh work.
    # A terminal no-Decision result retains Stage 16C's original settled contract.
    from test_decision_refresh_integration import DeterministicProvider, refresh_dispatcher

    assert not await refresh_dispatcher(db, DeterministicProvider(db, invalid=True)).dispatch_once()
    settled = await reader(db).execute(actor)
    assert settled.state == "analysis_complete" and settled.poll_after_seconds is None
    assert not settled.results.decision_preparing and settled.results.decision is None
