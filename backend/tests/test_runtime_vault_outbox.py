import base64
import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import delete, select, text

from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.content_sync_requests import (
    SqlAlchemyContentPageSyncRequestUnitOfWork,
)
from app.infrastructure.persistence.initial_content_sync_requests import (
    SqlAlchemyInitialContentSyncRequestUnitOfWork,
)
from app.infrastructure.persistence.runtime_state import OutboxEvent, VaultSecret
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.social.application.content_metrics_sync_requests import (
    RequestContentMetricsSync,
    RequestContentMetricsSyncInput,
)
from app.social.application.content_sync_requests import (
    RequestContentPageSync,
    RequestContentPageSyncInput,
)
from app.social.application.incremental_content_sync_requests import (
    RequestIncrementalContentSync,
    RequestIncrementalContentSyncInput,
)
from app.social.application.initial_content_sync_requests import (
    RequestInitialContentSync,
    RequestInitialContentSyncInput,
)
from app.social.models import SocialAccount, SocialAccountSyncState, SocialPlatform
from app.workflows.content_metrics_sync import SyncSocialAccountContentMetricsWorkflowInput
from app.workflows.content_page_sync import SyncSocialAccountContentPageWorkflowInput
from app.workflows.incremental_content_sync import IncrementalSocialAccountContentSyncWorkflowInput
from app.workflows.initial_content_sync import InitialSocialAccountContentSyncWorkflowInput
from app.workflows.outbox import (
    ContentPageSyncOutboxDispatcher,
    ContentPageSyncOutboxWriter,
)
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import (
    isolated_migration_db as isolated_migration_db,
)

MASTER_KEY = base64.urlsafe_b64encode(b"v" * 32).decode()
WRONG_MASTER_KEY = base64.urlsafe_b64encode(b"w" * 32).decode()
TOKEN = "token-value-must-not-be-persisted-plain"


class FakeLauncher:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[SyncSocialAccountContentPageWorkflowInput] = []

    async def start(self, data: SyncSocialAccountContentPageWorkflowInput) -> str:
        self.calls.append(data)
        if self.error is not None:
            raise self.error
        return "workflow-id"


class FakeInitialLauncher:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[InitialSocialAccountContentSyncWorkflowInput] = []

    async def start(self, data: InitialSocialAccountContentSyncWorkflowInput) -> str:
        self.calls.append(data)
        if self.error is not None:
            raise self.error
        return "initial-workflow-id"


class FakeMetricsLauncher:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[SyncSocialAccountContentMetricsWorkflowInput] = []

    async def start(self, data: SyncSocialAccountContentMetricsWorkflowInput) -> str:
        self.calls.append(data)
        if self.error is not None:
            raise self.error
        return "metrics-workflow-id"


class FakeIncrementalLauncher:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[IncrementalSocialAccountContentSyncWorkflowInput] = []

    async def start(self, data: IncrementalSocialAccountContentSyncWorkflowInput) -> str:
        self.calls.append(data)
        if self.error is not None:
            raise self.error
        return "incremental-workflow-id"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_postgres_vault_is_cross_runtime_encrypted_replaceable_and_deletable() -> None:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    vault_a = PostgresEncryptedTokenVault(MASTER_KEY)
    vault_b = PostgresEncryptedTokenVault(MASTER_KEY)
    reference = await vault_a.store(TOKEN)
    try:
        assert await vault_b.retrieve(reference) == TOKEN
        assert await PostgresEncryptedTokenVault(WRONG_MASTER_KEY).retrieve(reference) is None
        assert await vault_b.replace(reference, "replacement-token") == reference
        assert await vault_a.retrieve(reference) == "replacement-token"
        async with SessionLocal() as session:
            row = await session.get(VaultSecret, UUID(reference))
            assert row is not None
            assert TOKEN.encode() not in row.ciphertext
            row.ciphertext = b"corrupt"
            await session.commit()
        assert await vault_a.retrieve(reference) is None
        await vault_a.delete(reference)
        assert await vault_b.retrieve(reference) is None
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(VaultSecret).where(VaultSecret.id == UUID(reference)))
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_outbox_claims_dispatches_and_retries_without_secret_payloads() -> None:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    data = SyncSocialAccountContentPageWorkflowInput(
        creator_id=uuid4(), social_account_id=uuid4(), cursor="after-1", page_size=25
    )
    writer = ContentPageSyncOutboxWriter()
    event_id = await writer.write(data)
    try:
        assert await writer.write(data) == event_id
        failing = ContentPageSyncOutboxDispatcher(FakeLauncher(RuntimeError("temporary")))
        assert not await failing.dispatch_once()
        async with SessionLocal() as session:
            event = await session.get(OutboxEvent, event_id)
            assert event is not None
            assert event.attempt_count == 1 and event.dispatched_at is None
            first_available_at = event.available_at
            assert first_available_at > datetime.now(UTC)
            assert event.last_error == "dispatch_failed:RuntimeError"
            assert "token" not in str(event.payload).lower()
        assert not await ContentPageSyncOutboxDispatcher(FakeLauncher()).dispatch_once()
        async with SessionLocal() as session:
            event = await session.get(OutboxEvent, event_id)
            assert event is not None
            event.available_at = datetime.now(UTC)
            await session.commit()
        second_failure = ContentPageSyncOutboxDispatcher(FakeLauncher(RuntimeError("temporary")))
        assert not await second_failure.dispatch_once()
        async with SessionLocal() as session:
            event = await session.get(OutboxEvent, event_id)
            assert event is not None
            assert event.attempt_count == 2
            assert event.available_at - datetime.now(UTC) > timedelta(seconds=1)
            event.available_at = datetime.now(UTC)
            await session.commit()
        launcher = FakeLauncher()
        assert await ContentPageSyncOutboxDispatcher(launcher).dispatch_once()
        assert launcher.calls == [data]
        async with SessionLocal() as session:
            event = await session.get(OutboxEvent, event_id)
            assert event is not None
            assert event.attempt_count == 3 and event.dispatched_at is not None
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(OutboxEvent).where(OutboxEvent.id == event_id))
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_request_use_case_persists_coalesced_event_then_dispatches() -> None:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    creator_id = uuid4()
    account_id = uuid4()
    provider_account_id = f"outbox-account-{uuid4()}"
    command = RequestContentPageSyncInput(
        creator_id=creator_id,
        social_account_id=account_id,
        cursor="after-1",
        page_size=25,
    )
    event_id: UUID | None = None
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Outbox request creator"))
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=provider_account_id,
                raw_payload={"id": provider_account_id},
                fetched_at=datetime.now(UTC),
            )
        )
        await session.commit()
    try:
        service = RequestContentPageSync(SqlAlchemyContentPageSyncRequestUnitOfWork())
        first = await service.execute(command)
        event_id = first.outbox_event_id
        second = await service.execute(command)
        assert first.outbox_event_id == second.outbox_event_id
        async with SessionLocal() as session:
            event = await session.get(OutboxEvent, first.outbox_event_id)
            assert event is not None
            assert event.event_type == "social.content_page_sync.requested"
            assert event.payload == {
                "creator_id": str(creator_id),
                "social_account_id": str(account_id),
                "cursor": "after-1",
                "page_size": 25,
            }
        launcher = FakeLauncher()
        assert await ContentPageSyncOutboxDispatcher(launcher).dispatch_once()
        assert launcher.calls == [
            SyncSocialAccountContentPageWorkflowInput(
                creator_id=creator_id,
                social_account_id=account_id,
                cursor="after-1",
                page_size=25,
            )
        ]
        async with SessionLocal() as session:
            event = await session.get(OutboxEvent, first.outbox_event_id)
            assert event is not None and event.dispatched_at is not None
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            if event_id is not None:
                await session.execute(delete(OutboxEvent).where(OutboxEvent.id == event_id))
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_outbox_event_is_removed_when_caller_transaction_rolls_back() -> None:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    creator_id = uuid4()
    account_id = uuid4()
    provider_account_id = f"outbox-rollback-account-{uuid4()}"
    command = RequestContentPageSyncInput(
        creator_id=creator_id,
        social_account_id=account_id,
        cursor="rollback-page",
    )
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Outbox rollback creator"))
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=provider_account_id,
                raw_payload={"id": provider_account_id},
                fetched_at=datetime.now(UTC),
            )
        )
        await session.commit()
    try:
        uow = SqlAlchemyContentPageSyncRequestUnitOfWork()
        async with uow:
            event_id = await uow.enqueue_content_page_sync(command)
            await uow.rollback()
        async with SessionLocal() as session:
            assert await session.get(OutboxEvent, event_id) is None
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_initial_sync_request_persists_coalesces_and_dispatches() -> None:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    creator_id = uuid4()
    account_id = uuid4()
    provider_account_id = f"initial-outbox-account-{uuid4()}"
    command = RequestInitialContentSyncInput(
        creator_id=creator_id,
        social_account_id=account_id,
        page_size=25,
        max_pages=3,
    )
    event_id: UUID | None = None
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Initial outbox request creator"))
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=provider_account_id,
                raw_payload={"id": provider_account_id},
                fetched_at=datetime.now(UTC),
            )
        )
        await session.commit()
    try:
        rollback_uow = SqlAlchemyInitialContentSyncRequestUnitOfWork()
        async with rollback_uow:
            rolled_back_event_id = await rollback_uow.enqueue_initial_content_sync(command)
            await rollback_uow.rollback()
        async with SessionLocal() as session:
            assert await session.get(OutboxEvent, rolled_back_event_id) is None

        service = RequestInitialContentSync(SqlAlchemyInitialContentSyncRequestUnitOfWork())
        first = await service.execute(command)
        event_id = first.outbox_event_id
        assert first.outbox_event_id == (await service.execute(command)).outbox_event_id
        async with SessionLocal() as session:
            event = await session.get(OutboxEvent, event_id)
            assert event is not None
            assert event.event_type == "social.initial_content_sync.requested"
            assert event.payload == {
                "creator_id": str(creator_id),
                "social_account_id": str(account_id),
                "page_size": 25,
                "max_pages": 3,
            }
            assert "token" not in str(event.payload).lower()
        page_launcher = FakeLauncher()
        failing_initial_launcher = FakeInitialLauncher(RuntimeError("temporary"))
        failing_dispatcher = ContentPageSyncOutboxDispatcher(
            page_launcher, failing_initial_launcher
        )
        assert not await failing_dispatcher.dispatch_once()
        async with SessionLocal() as session:
            event = await session.get(OutboxEvent, event_id)
            assert event is not None
            assert event.attempt_count == 1 and event.dispatched_at is None
            event.available_at = datetime.now(UTC)
            await session.commit()
        initial_launcher = FakeInitialLauncher()
        dispatcher = ContentPageSyncOutboxDispatcher(page_launcher, initial_launcher)
        assert await dispatcher.dispatch_once()
        assert initial_launcher.calls == [
            InitialSocialAccountContentSyncWorkflowInput(
                creator_id=creator_id,
                social_account_id=account_id,
                page_size=25,
                max_pages=3,
            )
        ]
        async with SessionLocal() as session:
            event = await session.get(OutboxEvent, event_id)
            assert event is not None
            assert event.attempt_count == 2 and event.dispatched_at is not None
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            if event_id is not None:
                await session.execute(delete(OutboxEvent).where(OutboxEvent.id == event_id))
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_incremental_request_and_sync_state_persist_and_dispatch() -> None:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    creator_id, account_id = uuid4(), uuid4()
    provider_account_id = f"incremental-account-{uuid4()}"
    command = RequestIncrementalContentSyncInput(
        creator_id=creator_id, social_account_id=account_id, page_size=25, max_pages=3
    )
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Incremental creator"))
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=provider_account_id,
                raw_payload={"id": provider_account_id},
                fetched_at=datetime.now(UTC),
            )
        )
        session.add(
            SocialAccountSyncState(
                social_account_id=account_id,
                sync_kind="content",
                latest_known_provider_content_id="old",
            )
        )
        await session.commit()
    event_id: UUID | None = None
    try:
        service = RequestIncrementalContentSync(SqlAlchemyInitialContentSyncRequestUnitOfWork())
        first = await service.execute(command)
        event_id = first.outbox_event_id
        assert event_id == (await service.execute(command)).outbox_event_id
        async with SessionLocal() as session:
            event = await session.get(OutboxEvent, event_id)
            state = await session.scalar(
                select(SocialAccountSyncState).where(
                    SocialAccountSyncState.social_account_id == account_id
                )
            )
            assert event is not None
            assert event.event_type == "social.incremental_content_sync.requested"
            assert event.payload == {
                "creator_id": str(creator_id),
                "social_account_id": str(account_id),
                "page_size": 25,
                "max_pages": 3,
            }
            assert state is not None and state.latest_known_provider_content_id == "old"
            assert "token" not in str(event.payload).lower()
        page_launcher, launcher = FakeLauncher(), FakeIncrementalLauncher()
        dispatcher = ContentPageSyncOutboxDispatcher(
            page_launcher, incremental_sync_launcher=launcher
        )
        assert await dispatcher.dispatch_once()
        assert launcher.calls == [
            IncrementalSocialAccountContentSyncWorkflowInput(
                creator_id=creator_id, social_account_id=account_id, page_size=25, max_pages=3
            )
        ]
        async with SessionLocal() as session:
            event = await session.get(OutboxEvent, event_id)
            assert event is not None and event.dispatched_at is not None
        next_event_id = (await service.execute(command)).outbox_event_id
        assert next_event_id != event_id
        async with SessionLocal() as session:
            next_event = await session.get(OutboxEvent, next_event_id)
            assert next_event is not None and next_event.dispatched_at is None
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.execute(delete(OutboxEvent).where(OutboxEvent.aggregate_id == account_id))
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_metrics_request_outbox_coalesces_rolls_back_and_dispatches() -> None:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    creator_id, account_id = uuid4(), uuid4()
    now = datetime.now(UTC)
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Metrics outbox creator"))
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.commit()
    event_id: UUID | None = None
    try:
        command = RequestContentMetricsSyncInput(
            creator_id=creator_id, social_account_id=account_id, max_items=3
        )
        service = RequestContentMetricsSync(SqlAlchemyInitialContentSyncRequestUnitOfWork())
        event_id = (await service.execute(command)).outbox_event_id
        assert event_id == (await service.execute(command)).outbox_event_id
        async with SessionLocal() as session:
            event = await session.get(OutboxEvent, event_id)
            assert event is not None
            assert event.event_type == "social.content_metrics_sync.requested"
            assert event.payload == {
                "creator_id": str(creator_id),
                "social_account_id": str(account_id),
                "max_items": 3,
            }
            assert "token" not in str(event.payload).lower()
        failed = ContentPageSyncOutboxDispatcher(
            FakeLauncher(), metrics_sync_launcher=FakeMetricsLauncher(RuntimeError("temporary"))
        )
        assert not await failed.dispatch_once()
        async with SessionLocal() as session:
            event = await session.get(OutboxEvent, event_id)
            assert event is not None
            event.available_at = datetime.now(UTC)
            await session.commit()
        launcher = FakeMetricsLauncher()
        assert await ContentPageSyncOutboxDispatcher(
            FakeLauncher(), metrics_sync_launcher=launcher
        ).dispatch_once()
        assert launcher.calls == [
            SyncSocialAccountContentMetricsWorkflowInput(
                creator_id=creator_id, social_account_id=account_id, max_items=3
            )
        ]
        async with SessionLocal() as session:
            event = await session.get(OutboxEvent, event_id)
            assert (
                event is not None and event.attempt_count == 2 and event.dispatched_at is not None
            )
        next_event_id = (await service.execute(command)).outbox_event_id
        assert next_event_id != event_id
        async with SessionLocal() as session:
            next_event = await session.get(OutboxEvent, next_event_id)
            assert next_event is not None and next_event.dispatched_at is None
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.execute(delete(OutboxEvent).where(OutboxEvent.aggregate_id == account_id))
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_outbox_active_deduplication_migration_round_trip_retains_latest_dispatched(
    isolated_migration_db: MigrationDatabase,
) -> None:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    event_type = "test.outbox.deduplication"
    deduplication_key = f"round-trip-{uuid4()}"
    older_id, newer_id = uuid4(), uuid4()
    db = isolated_migration_db
    async with db.sessions() as session:
        session.add_all(
            [
                OutboxEvent(
                    id=older_id,
                    event_type=event_type,
                    aggregate_id=uuid4(),
                    payload={},
                    deduplication_key=deduplication_key,
                    dispatched_at=datetime(2026, 9, 10, tzinfo=UTC),
                ),
                OutboxEvent(
                    id=newer_id,
                    event_type=event_type,
                    aggregate_id=uuid4(),
                    payload={},
                    deduplication_key=deduplication_key,
                    dispatched_at=datetime(2026, 9, 11, tzinfo=UTC),
                ),
            ]
        )
        await session.commit()

    await db.engine.dispose()
    try:
        with migration_url(db.url):
            command.downgrade(alembic_config(), "0015_brief_source_proposal")
        async with db.sessions() as session:
            remaining = list(
                await session.scalars(
                    select(OutboxEvent.id).where(OutboxEvent.deduplication_key == deduplication_key)
                )
            )
            constraint = await session.scalar(
                text(
                    "SELECT conname FROM pg_constraint WHERE conname = 'outbox_event_deduplication'"
                )
            )
        assert remaining == [newer_id]
        assert constraint == "outbox_event_deduplication"
    finally:
        with migration_url(db.url):
            command.upgrade(alembic_config(), "head")
        async with db.sessions() as session:
            await session.execute(
                delete(OutboxEvent).where(OutboxEvent.id.in_([older_id, newer_id]))
            )
            await session.commit()
        await db.engine.dispose()
