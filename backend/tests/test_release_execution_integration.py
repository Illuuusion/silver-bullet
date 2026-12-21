"""Настоящий PostgreSQL: legacy hold, ownership, retry, leases и Activity fence."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update
from temporalio.exceptions import ApplicationError

from app.content.models import ContentItem, ContentMediaAsset
from app.creators.models import Creator
from app.identity.models import User
from app.infrastructure.persistence.analysis_execution import AnalysisExecution
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.social.models import SocialAccount, SocialPlatform
from app.workflows.analysis_status import AnalysisStatusInput
from app.workflows.outbox import (
    ContentPageSyncOutboxDispatcher,
    _workflow_input,  # pyright: ignore[reportPrivateUsage]
)
from app.workflows.release_execution import (
    MediaExecutionPolicy,
    MediaGrant,
    ReleaseActivityFence,
)
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class Launcher:
    def __init__(self) -> None:
        self.calls: list[Any] = []
        self.fail = False

    async def start(self, data: Any) -> str:
        self.calls.append(data)
        if self.fail:
            raise RuntimeError("synthetic transient failure")
        return "synthetic"


async def setup(db: MigrationDatabase, path: Path):
    user, creator, account, item, asset = (uuid4() for _ in range(5))
    now = datetime.now(UTC)
    async with db.sessions.begin() as session:
        session.add(User(id=user))
        await session.flush()
        session.add(Creator(id=creator, owner_user_id=user, display_name="synthetic"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account,
                creator_id=creator,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account),
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        session.add(
            ContentItem(
                id=item,
                social_account_id=account,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(item),
                kind="short_video",
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        session.add(
            ContentMediaAsset(
                id=asset,
                content_item_id=item,
                media_kind="video",
                acquisition_state="stored",
                source_revision=1,
                sha256="a" * 64,
                storage_key="synthetic",
                content_type="video/mp4",
                byte_size=1,
            )
        )
        await session.flush()
        # Ровно 28 legacy-событий. Никакой импорт пользовательских payloads.
        for i in range(28):
            session.add(
                OutboxEvent(
                    event_type="media.ocr.requested" if i < 14 else "media.transcription.requested",
                    aggregate_id=asset,
                    payload={"asset_id": str(asset)},
                    deduplication_key=f"legacy-{i}",
                )
            )
        grant = MediaGrant(
            event_id=uuid4(),
            event_type="media.ocr.requested",
            owner_id=user,
            account_id=account,
            asset_id=asset,
            generation=1,
            source_revision=1,
            source_sha256="a" * 64,
        )
        key, payload = grant.identity()
        session.add(
            OutboxEvent(
                id=grant.event_id,
                event_type=grant.event_type,
                aggregate_id=asset,
                payload=payload,
                deduplication_key=key,
            )
        )
    policy = MediaExecutionPolicy(
        version=1,
        not_before=now - timedelta(seconds=1),
        expires_at=now + timedelta(hours=1),
        grants=(grant,),
    )
    path.write_text(policy.model_dump_json())
    path.chmod(0o600)
    return policy, grant, creator, item


async def inventory(db: MigrationDatabase) -> str:
    async with db.sessions() as session:
        rows = (
            await session.scalars(
                select(OutboxEvent)
                .where(OutboxEvent.deduplication_key.like("legacy-%"))
                .order_by(OutboxEvent.id)
            )
        ).all()
        return repr(
            [{c.name: getattr(r, c.name) for c in OutboxEvent.__table__.columns} for r in rows]
        )


async def test_hold_retry_ack_loss_restart_and_concurrent_claim(
    isolated_migration_db: MigrationDatabase,
    tmp_path: Path,
) -> None:
    db = isolated_migration_db
    policy, grant, _, _ = await setup(db, tmp_path / "policy")
    before = await inventory(db)
    launcher = Launcher()

    def dispatcher():
        return ContentPageSyncOutboxDispatcher(
            launcher,
            media_launchers={grant.event_type: launcher},
            session_factory=db.sessions,
            eligibility=policy.predicate,
        )

    launcher.fail = True
    assert not await dispatcher().dispatch_once()
    async with db.sessions.begin() as session:
        row = await session.get(OutboxEvent, grant.event_id)
        assert row and row.attempt_count == 1 and row.dispatched_at is None
        row.available_at = datetime.now(UTC) - timedelta(seconds=1)
    launcher.fail = False
    # Имитация crash после claim, до ack. Новый процесс ждёт окончания lease.
    claimed = await dispatcher()._claim_next()  # pyright: ignore[reportPrivateUsage]
    assert claimed
    assert not await dispatcher().dispatch_once()
    await launcher.start(claimed.workflow_input)
    async with db.sessions.begin() as session:
        await session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.id == grant.event_id)
            .values(claimed_until=datetime.now(UTC) - timedelta(seconds=1))
        )
    results = await asyncio.gather(*(dispatcher().dispatch_once() for _ in range(4)))
    assert sum(results) == 1
    assert not await dispatcher().dispatch_once()
    assert launcher.calls[-1] == launcher.calls[-2]
    async with db.sessions() as session:
        row = await session.get(OutboxEvent, grant.event_id)
        assert row and row.attempt_count == 3 and row.dispatched_at is not None
        assert await session.scalar(select(func.count()).select_from(OutboxEvent)) == 29
    assert await inventory(db) == before


@pytest.mark.parametrize(
    "change",
    [
        "owner",
        "account",
        "revision",
        "hash",
        "generation",
        "payload",
        "producer",
        "before",
        "expired",
        "unknown",
    ],
)
async def test_dispatch_and_activity_deny_stale_or_foreign_work(
    isolated_migration_db: MigrationDatabase,
    tmp_path: Path,
    change: str,
) -> None:
    db = isolated_migration_db
    path = tmp_path / "policy"
    policy, grant, creator, _ = await setup(db, path)
    before = await inventory(db)
    _, payload = grant.identity()
    data = _workflow_input(grant.event_type, payload)
    fence = ReleaseActivityFence(path, db.sessions)
    await fence.authorize("observe_stored_video_text", data)
    marker = AnalysisStatusInput(
        "synthetic", grant.asset_id, "ocr", "running", 1, 1, source_sha256="a" * 64
    )
    await fence.authorize("record_analysis_execution", marker)
    async with db.sessions.begin() as session:
        if change == "owner":
            await session.execute(
                update(Creator).where(Creator.id == creator).values(owner_user_id=None)
            )
        elif change == "account":
            policy = policy.model_copy(
                update={"grants": (grant.model_copy(update={"account_id": uuid4()}),)}
            )
        elif change in {"revision", "hash"}:
            await session.execute(
                update(ContentMediaAsset)
                .where(ContentMediaAsset.id == grant.asset_id)
                .values(
                    **({"source_revision": 2} if change == "revision" else {"sha256": "b" * 64})
                )
            )
        elif change == "generation":
            session.add(
                AnalysisExecution(
                    execution_key="newer",
                    asset_id=grant.asset_id,
                    source_revision=1,
                    generation=2,
                    stage="ocr",
                    state="running",
                )
            )
        elif change in {"payload", "producer"}:
            await session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.id == grant.event_id)
                .values(
                    payload=payload
                    | ({"generation": 0} if change == "payload" else {"ocr_runtime_id": "other"})
                )
            )
        elif change == "before":
            await session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.id == grant.event_id)
                .values(created_at=policy.not_before - timedelta(seconds=1))
            )
        elif change == "expired":
            policy = policy.model_copy(
                update={"expires_at": datetime.now(UTC) - timedelta(seconds=1)}
            )
        elif change == "unknown":
            await session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.id == grant.event_id)
                .values(event_type="social.recent_import.requested")
            )
    path.write_text(policy.model_dump_json())
    with pytest.raises(ApplicationError, match="не разрешено"):
        await fence.authorize("observe_stored_video_text", data)
    launcher = Launcher()
    dispatcher = ContentPageSyncOutboxDispatcher(
        launcher,
        media_launchers={grant.event_type: launcher},
        session_factory=db.sessions,
        eligibility=policy.predicate,
    )
    assert not await dispatcher.dispatch_once()
    assert not launcher.calls
    assert await inventory(db) == before
    async with db.sessions() as session:
        row = await session.get(OutboxEvent, grant.event_id)
        assert row and row.attempt_count == 0


async def test_missing_policy_and_legacy_activity_fail_closed(
    isolated_migration_db: MigrationDatabase,
    tmp_path: Path,
) -> None:
    db = isolated_migration_db
    path = tmp_path / "policy"
    _, grant, _, _ = await setup(db, path)
    fence = ReleaseActivityFence(path, db.sessions)
    _, payload = grant.identity()
    legacy = _workflow_input(
        grant.event_type,
        {
            k: v
            for k, v in payload.items()
            if k not in {"generation", "source_revision", "source_sha256"}
        },
    )
    with pytest.raises(ApplicationError):
        await fence.authorize("observe_stored_video_text", legacy)
    with pytest.raises(ApplicationError):
        await fence.authorize("sync_social_account_content_page", legacy)
    path.unlink()
    with pytest.raises(FileNotFoundError):
        await ReleaseActivityFence(path, db.sessions).authorize("observe_stored_video_text", legacy)


@pytest.mark.temporal_integration
async def test_real_temporal_retry_and_worker_restart(
    isolated_migration_db: MigrationDatabase,
    tmp_path: Path,
) -> None:
    from typing import cast

    from temporalio.client import Client
    from temporalio.worker import Worker

    from app.config import get_settings
    from app.content.media_analysis_artifacts import (
        PersistLevelOneMediaAnalyses,
        VisualOcrAnalysisInput,
    )
    from app.content.visual_ocr import (
        ObserveStoredVideoText,
        VisualOcrResultV1,
        VisualOcrTransientError,
    )
    from app.infrastructure.temporal import (
        ContentTranscriptionLaunchStatus,
        TemporalVisualOcrLauncher,
    )
    from app.workflows.analysis_status_activities import AnalysisStatusActivities
    from app.workflows.visual_ocr import VisualOcrWorkflow, VisualOcrWorkflowInput
    from app.workflows.visual_ocr_activities import VisualOcrActivities

    db = isolated_migration_db
    path = tmp_path / "policy"
    _, grant, _, item = await setup(db, path)
    calls = 0
    writes = 0

    class Service(ObserveStoredVideoText):
        def __init__(self) -> None:
            pass

        async def execute(self, asset_id: Any) -> VisualOcrResultV1:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise VisualOcrTransientError("synthetic retry")
            return VisualOcrResultV1(
                schema_version=1,
                status="no_video",
                asset_id=asset_id,
                content_item_id=item,
                frame_sampling_version=data.frame_sampling_version,
                ocr_version=data.ocr_version,
                ocr_runtime_id=data.ocr_runtime_id,
                ocr_config_version=data.ocr_config_version,
                language="eng",
                frames=(),
            )

    class Writer:
        async def ocr(self, data: VisualOcrAnalysisInput) -> None:
            nonlocal writes
            writes += 1

    client = await Client.connect(get_settings().temporal_target)
    queue = f"final-gate-{uuid4()}"
    launcher = TemporalVisualOcrLauncher(client, task_queue=queue)
    data = cast(VisualOcrWorkflowInput, _workflow_input(grant.event_type, grant.identity()[1]))

    def worker():
        activities = VisualOcrActivities(Service(), cast(PersistLevelOneMediaAnalyses, Writer()))
        return Worker(
            client,
            task_queue=queue,
            workflows=[VisualOcrWorkflow],
            activities=[
                AnalysisStatusActivities(db.sessions).record_analysis_execution,
                activities.observe_stored_video_text,
            ],
            interceptors=[ReleaseActivityFence(path, db.sessions)],
        )

    before = await inventory(db)
    async with worker():
        started = await launcher.start(data)
        assert started.status == ContentTranscriptionLaunchStatus.STARTED
        result = await client.get_workflow_handle(
            started.workflow_id, result_type=VisualOcrResultV1
        ).result()
        assert result.status == "no_video"
    # Новый экземпляр worker и launcher: прежняя workflow identity не исполняется снова.
    async with worker():
        duplicate = await TemporalVisualOcrLauncher(client, task_queue=queue).start(data)
        assert duplicate.status == ContentTranscriptionLaunchStatus.ALREADY_COMPLETED
        legacy = VisualOcrWorkflowInput(asset_id=grant.asset_id)
        rejected = await launcher.start(legacy)
        from temporalio.client import WorkflowFailureError

        with pytest.raises(WorkflowFailureError):
            await client.get_workflow_handle(rejected.workflow_id).result()
    assert calls == 2 and writes == 1
    assert await inventory(db) == before
