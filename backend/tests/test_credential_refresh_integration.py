"""Disposable PostgreSQL refresh safety and generation/ownership races."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.persistence.credential_refresh import CredentialRefresh
from app.infrastructure.persistence.credential_refresh_schedule import enqueue_refreshes
from app.infrastructure.persistence.credential_upgrade import CredentialUpgrade
from app.infrastructure.persistence.runtime_state import OutboxEvent, VaultSecret
from app.infrastructure.persistence.social_connections import connection_record
from app.infrastructure.platforms.instagram.credential_upgrade import (
    InstagramCredentialUpgradeProvider,
    VerifiedCredential,
)
from app.social.application.connection_eligibility import is_verified_connection
from app.social.models import SocialConnection, SocialConnectionStatus
from app.workflows.credential_refresh import REFRESH_REQUESTED, CredentialRefreshInput
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_production_credential_upgrade_integration import Provider, setup

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def prepared(db: MigrationDatabase, age: timedelta = timedelta(days=46)):
    original, vault, _ = await setup(db)
    await CredentialUpgrade(
        vault, cast(InstagramCredentialUpgradeProvider, Provider()), db.sessions
    ).run(original)
    async with db.sessions() as session:
        row = await session.get(SocialConnection, original.connection_id)
        assert row is not None
        issued_at = await session.scalar(select(func.clock_timestamp() - age))
        assert isinstance(issued_at, datetime)
        row.credential_issued_at = issued_at
        row.access_token_expires_at = issued_at + timedelta(days=60)
        reference = row.access_token_secret_ref
        data = CredentialRefreshInput(
            connection_id=row.id,
            owner_id=original.owner_id,
            generation=row.authorization_generation,
        )
        await session.commit()
    assert reference is not None
    return data, vault, reference


class RefreshProvider:
    calls = 0

    async def refresh(self, token: str, *, issuer: str) -> VerifiedCredential:
        self.calls += 1
        return VerifiedCredential(token, 60 * 86400 + 17, ())


@pytest.mark.parametrize(
    "age,expected",
    [
        (timedelta(hours=23), "waiting"),
        (timedelta(hours=24), "refreshed"),
        (timedelta(days=60), "reconnect_required"),
    ],
)
async def test_provider_age_gate(
    isolated_migration_db: MigrationDatabase, age: timedelta, expected: str
):
    db = isolated_migration_db
    data, vault, _ = await prepared(db, age)
    provider = RefreshProvider()
    result = await CredentialRefresh(
        vault, cast(InstagramCredentialUpgradeProvider, provider), db.sessions
    ).run(replace(data, provider_age_only=True))
    assert result.state == expected
    assert provider.calls == int(expected == "refreshed")


async def test_atomic_success_and_stale_replay(isolated_migration_db: MigrationDatabase):
    db = isolated_migration_db
    data, vault, reference = await prepared(db)
    provider = RefreshProvider()
    service = CredentialRefresh(
        vault, cast(InstagramCredentialUpgradeProvider, provider), db.sessions
    )
    assert (await service.run(data)).state == "refreshed"
    async with db.sessions() as session:
        row = await session.get(SocialConnection, data.connection_id)
        assert row is not None and row.status == SocialConnectionStatus.ACTIVE
        assert row.authorization_generation == data.generation + 1
        assert row.last_refresh_at is not None
        assert row.access_token_expires_at == row.last_refresh_at + timedelta(
            seconds=60 * 86400 + 17
        )
        assert row.credential_issued_at == row.last_refresh_at
        assert row.access_token_secret_ref != reference
        old = await session.get(VaultSecret, UUID(reference))
        assert old is not None and old.deleted_at is not None
        assert is_verified_connection(connection_record(row), account_relation_valid=True)
    assert (await service.run(data)).state == "superseded"
    assert provider.calls == 1


@pytest.mark.parametrize(
    "failure",
    [
        "http",
        "timeout",
        "malformed",
        "encryption",
        "commit",
        "generation",
        "reconnect",
        "reference",
        "namespace",
    ],
)
async def test_failures_preserve_usable_credential(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch, failure: str
):
    db = isolated_migration_db
    data, vault, reference = await prepared(db)
    async with db.sessions() as session:
        ciphertext = await session.scalar(
            select(VaultSecret.ciphertext).where(VaultSecret.id == UUID(reference))
        )

    class Failing(RefreshProvider):
        async def refresh(self, token: str, *, issuer: str) -> VerifiedCredential:
            async with db.sessions() as session:
                row = await session.get(SocialConnection, data.connection_id)
                old = await session.get(VaultSecret, UUID(reference))
                assert row is not None and row.access_token_secret_ref == reference
                assert old is not None and old.deleted_at is None
                assert is_verified_connection(connection_record(row), account_relation_valid=True)
            if failure in {"http", "timeout", "malformed"}:
                raise RuntimeError("synthetic-private-error")
            if failure in {"generation", "reconnect", "reference", "namespace"}:
                async with db.sessions() as session:
                    row = await session.get(SocialConnection, data.connection_id)
                    assert row is not None
                    if failure == "generation":
                        row.authorization_generation += 1
                    if failure == "reconnect":
                        row.authorization_generation += 1
                        row.status = SocialConnectionStatus.PENDING
                    if failure == "reference":
                        row.access_token_secret_ref = await vault.store_in_session(
                            session, "synthetic-replacement"
                        )
                    if failure == "namespace":
                        row.provider_issuer = "new-app"
                    await session.commit()
            return await super().refresh(token, issuer=issuer)

    if failure == "encryption":

        def broken(_token: str):
            raise RuntimeError("synthetic-private-error")

        monkeypatch.setattr(vault, "_encrypt", broken)
    if failure == "commit":
        original_commit = AsyncSession.commit

        async def broken_commit(session: AsyncSession):
            if any(
                isinstance(row, SocialConnection) and row.authorization_generation > data.generation
                for row in session.identity_map.values()
            ):
                raise RuntimeError("synthetic-private-error")
            await original_commit(session)

        monkeypatch.setattr(AsyncSession, "commit", broken_commit)
    provider = Failing()
    service = CredentialRefresh(
        vault, cast(InstagramCredentialUpgradeProvider, provider), db.sessions
    )
    result = await service.run(data)
    assert result.state == (
        "superseded"
        if failure in {"generation", "reconnect", "reference", "namespace"}
        else "maintenance_retry"
    )
    async with db.sessions() as session:
        row = await session.get(SocialConnection, data.connection_id)
        old = await session.get(VaultSecret, UUID(reference))
        assert row is not None and old is not None and old.deleted_at is None
        assert bool(old.ciphertext == ciphertext)
        if result.state == "maintenance_retry":
            assert (
                row.status == SocialConnectionStatus.ACTIVE
                and row.access_token_secret_ref == reference
            )
            assert is_verified_connection(connection_record(row), account_relation_valid=True)
            assert result.retry_after_seconds == 6 * 3600
            assert (await service.run(data)).state == "waiting"


async def test_account_identity_change_is_rejected_and_refresh_keeps_original_account(
    isolated_migration_db: MigrationDatabase,
):
    from sqlalchemy.exc import DBAPIError

    from app.social.models import SocialAccount

    db = isolated_migration_db
    data, vault, _ = await prepared(db)
    async with db.sessions() as session:
        connection = await session.get(SocialConnection, data.connection_id)
        assert connection is not None
        account_id = connection.social_account_id
        account = await session.get(SocialAccount, account_id)
        assert account is not None
        original_identity = account.external_account_id
    with pytest.raises(DBAPIError, match="ownership and identity are immutable"):
        async with db.sessions.begin() as session:
            await session.execute(
                update(SocialAccount)
                .where(SocialAccount.id == account_id)
                .values(external_account_id="synthetic-forbidden-identity")
            )
    result = await CredentialRefresh(
        vault, cast(InstagramCredentialUpgradeProvider, RefreshProvider()), db.sessions
    ).run(data)
    assert result.state == "refreshed"
    async with db.sessions() as session:
        connection = await session.get(SocialConnection, data.connection_id)
        account = await session.get(SocialAccount, account_id)
        assert connection is not None and connection.social_account_id == account_id
        assert account is not None and account.external_account_id == original_identity


async def test_concurrent_refresh_and_schedule_deduplication(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    data, vault, _ = await prepared(db)
    assert await enqueue_refreshes(db.sessions) == 1
    assert await enqueue_refreshes(db.sessions) == 0
    entered, release = asyncio.Event(), asyncio.Event()

    class Waiting(RefreshProvider):
        async def refresh(self, token: str, *, issuer: str):
            entered.set()
            await release.wait()
            return await super().refresh(token, issuer=issuer)

    provider = Waiting()
    service = CredentialRefresh(
        vault, cast(InstagramCredentialUpgradeProvider, provider), db.sessions
    )
    first = asyncio.create_task(service.run(data))
    await asyncio.wait_for(entered.wait(), 10)
    assert (await service.run(data)).state == "refreshing"
    release.set()
    assert (await first).state == "refreshed" and provider.calls == 1
    assert await enqueue_refreshes(db.sessions) == 0
    async with db.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.event_type == REFRESH_REQUESTED)
            )
            == 1
        )


async def test_six_hour_recovery_and_next_generation_schedule(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    data, vault, reference = await prepared(db)

    class Retry(RefreshProvider):
        failed = False

        async def refresh(self, token: str, *, issuer: str):
            if not self.failed:
                self.failed = True
                raise RuntimeError("synthetic-private-error")
            return await super().refresh(token, issuer=issuer)

    provider = Retry()
    service = CredentialRefresh(
        vault, cast(InstagramCredentialUpgradeProvider, provider), db.sessions
    )
    assert (await service.run(data)).state == "maintenance_retry"
    assert await vault.retrieve(reference) is not None
    async with db.sessions() as session:
        await session.execute(
            update(SocialConnection)
            .where(SocialConnection.id == data.connection_id)
            .values(refresh_failed_at=func.clock_timestamp() - timedelta(hours=6))
        )
        await session.commit()
    assert (await service.run(data)).state == "refreshed"
    async with db.sessions() as session:
        await session.execute(
            update(SocialConnection)
            .where(SocialConnection.id == data.connection_id)
            .values(
                credential_issued_at=func.clock_timestamp() - timedelta(days=46),
                access_token_expires_at=func.clock_timestamp() + timedelta(days=14),
            )
        )
        await session.commit()
    assert await enqueue_refreshes(db.sessions) == 1
    assert await enqueue_refreshes(db.sessions) == 0


@pytest.mark.temporal_integration
async def test_outbox_temporal_refresh_duplicate_and_history(
    isolated_migration_db: MigrationDatabase,
):
    from os import environ
    from uuid import uuid4

    from temporalio import activity
    from temporalio.client import Client
    from temporalio.worker import Worker

    from app.infrastructure.temporal import (
        TemporalContentPageSyncLauncher,
        TemporalCredentialRefreshLauncher,
    )
    from app.workflows.credential_refresh import (
        CredentialRefreshResult,
        CredentialRefreshWorkflow,
        credential_refresh_workflow_id,
    )
    from app.workflows.outbox import ContentPageSyncOutboxDispatcher

    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires local Temporal")
    db = isolated_migration_db
    data, vault, _ = await prepared(db)
    assert await enqueue_refreshes(db.sessions) == 1
    client = await Client.connect("localhost:7233")
    queue = f"refresh-test-{uuid4()}"
    provider = RefreshProvider()

    @activity.defn(name="refresh_instagram_credential")
    async def refresh(payload: CredentialRefreshInput) -> CredentialRefreshResult:
        return await CredentialRefresh(
            vault, cast(InstagramCredentialUpgradeProvider, provider), db.sessions
        ).run(payload)

    launcher = TemporalCredentialRefreshLauncher(client, queue)
    dispatcher = ContentPageSyncOutboxDispatcher(
        TemporalContentPageSyncLauncher(client),
        credential_refresh_launcher=launcher,
        session_factory=db.sessions,
    )
    async with Worker(
        client, task_queue=queue, workflows=[CredentialRefreshWorkflow], activities=[refresh]
    ):
        assert await dispatcher.dispatch_once()
        handle = client.get_workflow_handle(credential_refresh_workflow_id(data))
        assert await asyncio.wait_for(handle.result(), 30) == "refreshed"
        assert await launcher.start(data) == credential_refresh_workflow_id(data)
        assert not await dispatcher.dispatch_once()
    assert provider.calls == 1
    history = str((await handle.fetch_history()).to_json())
    assert all(
        value not in history
        for value in (
            "synthetic-durable",
            "test-only-token",
            "access_token",
            "secret_ref",
            "resource",
            "principal",
        )
    )


async def test_expiry_during_vault_load_never_calls_provider(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
):
    db = isolated_migration_db
    data, vault, _ = await prepared(db)
    original = vault.retrieve

    async def retrieve(reference: str):
        token = await original(reference)
        async with db.sessions() as session:
            await session.execute(
                update(SocialConnection)
                .where(SocialConnection.id == data.connection_id)
                .values(access_token_expires_at=func.clock_timestamp() - timedelta(seconds=1))
            )
            await session.commit()
        return token

    monkeypatch.setattr(vault, "retrieve", retrieve)
    provider = RefreshProvider()
    result = await CredentialRefresh(
        vault, cast(InstagramCredentialUpgradeProvider, provider), db.sessions
    ).run(data)
    assert result.state == "reconnect_required" and provider.calls == 0
    async with db.sessions() as session:
        row = await session.get(SocialConnection, data.connection_id)
        assert row is not None and row.status == SocialConnectionStatus.EXPIRED
        assert row.refresh_attempt_id is None


@pytest.mark.parametrize("missing", [True, False])
async def test_missing_secret_vs_decryption_failure(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch, missing: bool
):
    db = isolated_migration_db
    data, vault, reference = await prepared(db)
    if missing:
        async with db.sessions() as session:
            old = await session.get(VaultSecret, UUID(reference))
            assert old is not None
            old.deleted_at = await session.scalar(select(func.clock_timestamp()))
            await session.commit()
    else:

        async def unreadable(_reference: str):
            return None

        monkeypatch.setattr(vault, "retrieve", unreadable)
    provider = RefreshProvider()
    result = await CredentialRefresh(
        vault, cast(InstagramCredentialUpgradeProvider, provider), db.sessions
    ).run(data)
    assert result.state == ("reconnect_required" if missing else "maintenance_retry")
    assert provider.calls == 0
    async with db.sessions() as session:
        row = await session.get(SocialConnection, data.connection_id)
        assert row is not None
        assert row.status == (
            SocialConnectionStatus.ERROR if missing else SocialConnectionStatus.ACTIVE
        )


async def test_old_attempt_result_cannot_overwrite_new_claim(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    data, vault, _ = await prepared(db)
    entered, release = asyncio.Event(), asyncio.Event()

    class Waiting(RefreshProvider):
        async def refresh(self, token: str, *, issuer: str):
            entered.set()
            await release.wait()
            return await super().refresh(token, issuer=issuer)

    first_service = CredentialRefresh(
        vault, cast(InstagramCredentialUpgradeProvider, Waiting()), db.sessions
    )
    first = asyncio.create_task(first_service.run(data))
    await asyncio.wait_for(entered.wait(), 10)
    async with db.sessions() as session:
        await session.execute(
            update(SocialConnection)
            .where(SocialConnection.id == data.connection_id)
            .values(refresh_started_at=func.clock_timestamp() - timedelta(seconds=91))
        )
        await session.commit()
    second = CredentialRefresh(
        vault, cast(InstagramCredentialUpgradeProvider, RefreshProvider()), db.sessions
    )
    assert (await second.run(data)).state == "refreshed"
    release.set()
    assert (await first).state == "superseded"
    async with db.sessions() as session:
        row = await session.get(SocialConnection, data.connection_id)
        assert row is not None and row.authorization_generation == data.generation + 1


async def test_real_import_remains_available_during_recoverable_refresh_failure(
    isolated_migration_db: MigrationDatabase,
):
    from app.infrastructure.persistence.recent_imports import SqlAlchemyRecentImportUnitOfWork
    from app.infrastructure.platforms.instagram.recent_import import InstagramRecentImportProvider
    from app.social.application.recent_import import RecentContentImport
    from test_instagram_oauth_adapter import FakeInstagramHttpClient
    from test_production_credential_upgrade import config

    db = isolated_migration_db
    data, vault, _ = await prepared(db)
    async with db.sessions() as session:
        row = await session.get(SocialConnection, data.connection_id)
        assert row is not None and row.social_account_id is not None
        creator_id, account_id = row.creator_id, row.social_account_id

    async def import_empty():
        importer = RecentContentImport(
            vault,
            InstagramRecentImportProvider(config(), FakeInstagramHttpClient([{"data": []}])),
            SqlAlchemyRecentImportUnitOfWork(db.sessions),
            basic_scope="instagram_business_basic",
            insights_scope="instagram_business_manage_insights",
            require_durable_credential=True,
        )
        started = await importer.start(creator_id, account_id)
        assert started.import_id is not None
        assert (await importer.page(started.import_id, 0)).status.state == "completed"

    class Failing(RefreshProvider):
        async def refresh(self, token: str, *, issuer: str):
            await import_empty()
            raise RuntimeError("synthetic-private-error")

    result = await CredentialRefresh(
        vault, cast(InstagramCredentialUpgradeProvider, Failing()), db.sessions
    ).run(data)
    assert result.state == "maintenance_retry"
    await import_empty()
