"""Disposable PostgreSQL: atomic activation, races, rollback, login and gate."""

import asyncio
import base64
from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.creators.models import Creator
from app.identity.models import User
from app.infrastructure.persistence.credential_upgrade import CredentialUpgrade
from app.infrastructure.persistence.runtime_state import OutboxEvent, VaultSecret
from app.infrastructure.persistence.social_connections import connection_record
from app.infrastructure.platforms.instagram.credential_upgrade import VerifiedCredential
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.social.application.connection_eligibility import is_verified_connection
from app.social.models import SocialConnection, SocialConnectionStatus
from app.workflows.credential_upgrade import UPGRADE_REQUESTED, CredentialUpgradeInput
from test_instagram_auth_integration import authorization, persistence
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def setup(
    db: MigrationDatabase,
    grants: tuple[str, ...] = (),
    *,
    subject: str = "principal",
    resource: str = "resource",
):
    result, account = authorization(subject, resource)
    result = replace(result, tokens=replace(result.tokens, granted_scopes=grants))
    issued = await persistence(db).complete(
        result, account, signup_enabled=True, previous_session=""
    )
    vault = PostgresEncryptedTokenVault(base64.urlsafe_b64encode(b"x" * 32).decode(), db.sessions)
    async with db.sessions() as session:
        row = await session.scalar(select(SocialConnection))
        assert row is not None
        data = CredentialUpgradeInput(
            connection_id=row.id,
            owner_id=issued.session.user_id,
            generation=row.authorization_generation,
        )
        reference = row.access_token_secret_ref
        assert reference is not None
        assert not is_verified_connection(connection_record(row), account_relation_valid=True)
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.event_type == UPGRADE_REQUESTED)
            )
            == 1
        )
    return data, vault, reference


class Provider:
    calls = 0

    async def upgrade(
        self, _token: str, *, subject: str, resource: str, issuer: str
    ) -> VerifiedCredential:
        self.calls += 1
        return VerifiedCredential(
            "synthetic-durable",
            60 * 86400 + 123,
            ("instagram_business_basic", "instagram_business_manage_insights"),
        )


async def test_atomic_upgrade_exact_expiry_idempotency_and_returning_login(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    data, vault, old_ref = await setup(db)
    provider = Provider()
    service = CredentialUpgrade(vault, provider, db.sessions)  # type: ignore[arg-type]
    assert await service.run(data) == "active"
    async with db.sessions() as session:
        row = await session.get(SocialConnection, data.connection_id)
        assert row is not None and row.credential_issued_at is not None
        assert row.status == SocialConnectionStatus.ACTIVE and row.credential_kind == "long_lived"
        assert row.authorization_generation == data.generation + 1
        assert row.access_token_expires_at == row.credential_issued_at + timedelta(
            seconds=60 * 86400 + 123
        )
        assert is_verified_connection(connection_record(row), account_relation_valid=True)
        new_ref = row.access_token_secret_ref
        assert new_ref is not None and new_ref != old_ref
        old = await session.get(VaultSecret, UUID(old_ref))
        new = await session.get(VaultSecret, UUID(new_ref))
        assert old is not None and old.deleted_at is not None
        assert new is not None and b"synthetic-durable" not in new.ciphertext
    assert await service.run(data) == "active"
    assert provider.calls == 1
    issued = await persistence(db).complete(
        *authorization(), signup_enabled=False, previous_session=""
    )
    assert issued.connection_state == "connected"
    async with db.sessions() as session:
        row = await session.get(SocialConnection, data.connection_id)
        assert row is not None and row.access_token_secret_ref == new_ref
        assert row.authorization_generation == data.generation + 1
    assert await vault.retrieve(new_ref) == "synthetic-durable"


@pytest.mark.parametrize(
    "failure",
    [
        "exchange",
        "identity",
        "resource",
        "encryption",
        "commit",
        "generation",
        "owner",
        "reconnect",
        "expired",
    ],
)
async def test_failure_preserves_previous_credential_and_never_activates(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    db = isolated_migration_db
    data, vault, reference = await setup(db)
    async with db.sessions() as session:
        ciphertext = await session.scalar(
            select(VaultSecret.ciphertext).where(VaultSecret.id == UUID(reference))
        )

    class Failing(Provider):
        async def upgrade(self, token: str, *, subject: str, resource: str, issuer: str):
            async with db.sessions() as session:
                pending = await session.get(SocialConnection, data.connection_id)
                assert pending is not None and pending.status == SocialConnectionStatus.PENDING
                assert pending.access_token_secret_ref == reference
                assert pending.credential_upgrade_state == "upgrading"
            if failure in {"exchange", "identity", "resource"}:
                raise RuntimeError("synthetic-private-error")
            if failure == "generation":
                async with db.sessions() as session:
                    await session.execute(
                        update(SocialConnection).values(
                            authorization_generation=data.generation + 1
                        )
                    )
                    await session.commit()
            if failure == "owner":
                async with db.sessions() as session:
                    session.add(User(id=(new_owner := uuid4()), status="active"))
                    await session.flush()
                    await session.execute(update(Creator).values(owner_user_id=new_owner))
                    await session.commit()
            if failure == "reconnect":
                await persistence(db).complete(
                    *authorization(), signup_enabled=False, previous_session=""
                )
            return await super().upgrade(token, subject=subject, resource=resource, issuer=issuer)

    if failure == "encryption":

        def broken(_token: str):
            raise RuntimeError("synthetic-private-error")

        monkeypatch.setattr(vault, "_encrypt", broken)
    if failure == "commit":
        original = AsyncSession.commit

        async def broken_commit(session: AsyncSession):
            if any(
                isinstance(row, SocialConnection) and row.status == SocialConnectionStatus.ACTIVE
                for row in session.identity_map.values()
            ):
                raise RuntimeError("synthetic-private-error")
            await original(session)

        monkeypatch.setattr(AsyncSession, "commit", broken_commit)
    if failure == "expired":
        async with db.sessions() as session:
            await session.execute(
                update(VaultSecret).values(created_at=func.now() - timedelta(hours=2))
            )
            await session.commit()
    service = CredentialUpgrade(vault, Failing(), db.sessions)  # type: ignore[arg-type]
    outcome = await service.run(data)
    assert outcome == (
        "superseded"
        if failure in {"generation", "owner", "reconnect"}
        else "reconnect_required"
        if failure == "expired"
        else "upgrade_retry"
    )
    async with db.sessions() as session:
        row = await session.get(SocialConnection, data.connection_id)
        assert row is not None and row.status == SocialConnectionStatus.PENDING
        assert not is_verified_connection(connection_record(row), account_relation_valid=True)
        old = await session.get(VaultSecret, UUID(reference))
        assert old is not None and old.ciphertext == ciphertext
        if failure != "reconnect":
            assert row.access_token_secret_ref == reference and old.deleted_at is None
        assert await session.scalar(select(func.count()).select_from(VaultSecret)) == (
            2 if failure == "reconnect" else 1
        )


async def test_concurrent_attempts_coalesce_and_retry_recovers(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    data, vault, reference = await setup(db)
    entered, release = asyncio.Event(), asyncio.Event()

    class Waiting(Provider):
        async def upgrade(self, token: str, *, subject: str, resource: str, issuer: str):
            entered.set()
            await release.wait()
            return await super().upgrade(token, subject=subject, resource=resource, issuer=issuer)

    provider = Waiting()
    service = CredentialUpgrade(vault, provider, db.sessions)  # type: ignore[arg-type]
    first = asyncio.create_task(service.run(data))
    await entered.wait()
    assert await service.run(data) == "upgrading"
    assert await vault.retrieve(reference) is not None
    release.set()
    assert await first == "active" and provider.calls == 1


async def test_transient_retry_uses_same_previous_credential(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    data, vault, reference = await setup(db)

    class Retry(Provider):
        failed = False

        async def upgrade(self, token: str, *, subject: str, resource: str, issuer: str):
            if not self.failed:
                self.failed = True
                raise RuntimeError("synthetic-private-error")
            return await super().upgrade(token, subject=subject, resource=resource, issuer=issuer)

    service = CredentialUpgrade(vault, Retry(), db.sessions)  # type: ignore[arg-type]
    assert await service.run(data) == "upgrade_retry"
    assert await vault.retrieve(reference) is not None
    assert await service.run(data) == "active"


async def test_wrong_owner_cannot_claim(isolated_migration_db: MigrationDatabase) -> None:
    db = isolated_migration_db
    data, vault, reference = await setup(db)
    wrong = CredentialUpgradeInput(
        connection_id=data.connection_id, owner_id=uuid4(), generation=data.generation
    )
    provider = Provider()
    assert await CredentialUpgrade(vault, provider, db.sessions).run(wrong) == "superseded"  # type: ignore[arg-type]
    assert provider.calls == 0 and await vault.retrieve(reference) is not None


async def test_real_stage16b_gate_pagination_and_current_metrics(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from app.content.models import ContentItem, MetricSnapshot
    from app.infrastructure.persistence.recent_imports import SqlAlchemyRecentImportUnitOfWork
    from app.infrastructure.platforms.instagram.recent_import import InstagramRecentImportProvider
    from app.social.application.errors import ContentSyncError
    from app.social.application.recent_import import RecentContentImport
    from test_instagram_oauth_adapter import FakeInstagramHttpClient
    from test_production_credential_upgrade import INSIGHTS, config

    db = isolated_migration_db
    data, vault, _ = await setup(db)
    async with db.sessions() as session:
        row = await session.get(SocialConnection, data.connection_id)
        assert row is not None and row.social_account_id is not None
        creator, account = row.creator_id, row.social_account_id
    media: dict[str, object] = {
        "data": [
            {
                "id": "444",
                "media_product_type": "REELS",
                "media_type": "VIDEO",
                "timestamp": "2026-01-01T00:00:00Z",
            }
        ]
    }
    photos: dict[str, object] = {
        "data": [{"id": "555", "media_type": "IMAGE"}],
        "paging": {
            "cursors": {"after": "synthetic-cursor"},
            "next": "https://graph.instagram.com/synthetic-next",
        },
    }
    provider = InstagramRecentImportProvider(
        config(), FakeInstagramHttpClient([photos, media, INSIGHTS])
    )

    def build():
        return RecentContentImport(
            vault,
            provider,
            SqlAlchemyRecentImportUnitOfWork(db.sessions),
            basic_scope="instagram_business_basic",
            insights_scope="instagram_business_manage_insights",
            require_durable_credential=True,
        )

    with pytest.raises(ContentSyncError):
        await build().start(creator, account)
    assert await CredentialUpgrade(vault, Provider(), db.sessions).run(data) == "active"  # type: ignore[arg-type]
    async with db.sessions() as session:
        await session.execute(update(SocialConnection).values(credential_kind=None))
        await session.commit()
    with pytest.raises(ContentSyncError):
        await build().start(creator, account)
    async with db.sessions() as session:
        await session.execute(update(SocialConnection).values(credential_kind="long_lived"))
        await session.commit()
    started = await build().start(creator, account)
    assert started.import_id is not None
    first = await build().page(started.import_id, 0)
    assert first.status.state == "importing" and first.status.skipped == 1
    final = await build().page(started.import_id, 1)
    assert final.status.state == "completed" and final.status.created == 1
    replay = await build().page(started.import_id, 1)
    assert replay.status.last_success_at is not None
    assert replay.status == replace(final.status, last_success_at=replay.status.last_success_at)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentItem)) == 1
        assert await session.scalar(select(func.count()).select_from(MetricSnapshot)) == 1


@pytest.mark.temporal_integration
async def test_automatic_login_outbox_temporal_upgrade_and_history_hygiene(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from os import environ

    from temporalio import activity
    from temporalio.client import Client
    from temporalio.worker import Worker

    from app.infrastructure.temporal import (
        TemporalContentPageSyncLauncher,
        TemporalCredentialUpgradeLauncher,
    )
    from app.workflows.credential_upgrade import (
        CredentialUpgradeWorkflow,
        credential_upgrade_workflow_id,
    )
    from app.workflows.outbox import ContentPageSyncOutboxDispatcher

    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires local Temporal")
    db = isolated_migration_db
    data, vault, _ = await setup(db)
    client = await Client.connect("localhost:7233")
    queue = f"upgrade-test-{uuid4()}"
    provider = Provider()

    @activity.defn(name="upgrade_instagram_credential")
    async def upgrade(payload: CredentialUpgradeInput) -> str:
        return await CredentialUpgrade(vault, provider, db.sessions).run(payload)  # type: ignore[arg-type]

    launcher = TemporalCredentialUpgradeLauncher(client, queue)
    dispatcher = ContentPageSyncOutboxDispatcher(
        TemporalContentPageSyncLauncher(client),
        credential_upgrade_launcher=launcher,
        session_factory=db.sessions,
    )
    async with Worker(
        client, task_queue=queue, workflows=[CredentialUpgradeWorkflow], activities=[upgrade]
    ):
        assert await dispatcher.dispatch_once()
        handle = client.get_workflow_handle(credential_upgrade_workflow_id(data))
        assert await asyncio.wait_for(handle.result(), 30) == "active"
        assert await launcher.start(data) == credential_upgrade_workflow_id(data)
    assert provider.calls == 1
    history = str((await handle.fetch_history()).to_json())
    assert all(
        value not in history
        for value in ("synthetic-durable", "test-only-token", "access_token", "secret_ref")
    )


@pytest.mark.parametrize(
    "content", ["zero", "photos", "reel_after_ten", "insights_denied", "later_insights_denied"]
)
async def test_content_independent_activation_and_bounded_import(
    isolated_migration_db: MigrationDatabase,
    content: str,
) -> None:

    from app.infrastructure.persistence.recent_imports import SqlAlchemyRecentImportUnitOfWork
    from app.infrastructure.platforms.instagram.credential_upgrade import (
        InstagramCredentialUpgradeProvider,
    )
    from app.infrastructure.platforms.instagram.oauth import InstagramOAuthAdapterError
    from app.infrastructure.platforms.instagram.recent_import import InstagramRecentImportProvider
    from app.social.application.recent_import import RecentContentImport
    from app.workflows.recent_import import RecentImportPageInput
    from app.workflows.recent_import_activities import RecentImportActivities
    from test_instagram_oauth_adapter import FakeInstagramHttpClient
    from test_production_credential_upgrade import INSIGHTS, PROFILE, TOKEN, config

    db = isolated_migration_db
    data, vault, _ = await setup(db, subject="111", resource="222")
    configuration = replace(config(), app_id="app")
    upgrade_http = FakeInstagramHttpClient([TOKEN, PROFILE])
    upgrade = InstagramCredentialUpgradeProvider(configuration, upgrade_http)
    assert await CredentialUpgrade(vault, upgrade, db.sessions).run(data) == "active"
    assert len(upgrade_http.requests) == 2
    async with db.sessions() as session:
        row = await session.get(SocialConnection, data.connection_id)
        assert row is not None and row.social_account_id is not None
        creator, account = row.creator_id, row.social_account_id
        reference, generation = row.access_token_secret_ref, row.authorization_generation
        assert is_verified_connection(connection_record(row), account_relation_valid=True)

    reel: dict[str, object] = {
        "data": [
            {
                "id": "444",
                "media_product_type": "REELS",
                "media_type": "VIDEO",
                "timestamp": "2026-01-01T00:00:00Z",
            }
        ]
    }
    photos: dict[str, object] = {"data": [{"id": str(i), "media_type": "IMAGE"} for i in range(5)]}
    responses: list[dict[str, object] | Exception] = (
        [{"data": []}]
        if content == "zero"
        else [photos]
        if content == "photos"
        else [
            {
                **photos,
                "paging": {
                    "cursors": {"after": "page-two"},
                    "next": "https://graph.instagram.com/synthetic-next",
                },
            },
            {
                **photos,
                "paging": {
                    "cursors": {"after": "page-three"},
                    "next": "https://graph.instagram.com/synthetic-next",
                },
            },
            reel,
            INSIGHTS,
        ]
        if content == "reel_after_ten"
        else [
            reel,
            InstagramOAuthAdapterError("authentication_or_permission_failure", status_code=403),
        ]
    )
    if content == "later_insights_denied":
        responses.insert(
            0,
            {
                **photos,
                "paging": {
                    "cursors": {"after": "later"},
                    "next": "https://graph.instagram.com/synthetic-next",
                },
            },
        )
    import_http = FakeInstagramHttpClient(responses)
    provider = InstagramRecentImportProvider(configuration, import_http)

    def build():
        return RecentContentImport(
            vault,
            provider,
            SqlAlchemyRecentImportUnitOfWork(db.sessions),
            basic_scope="instagram_business_basic",
            insights_scope="instagram_business_manage_insights",
            require_durable_credential=True,
        )

    started = await build().start(creator, account)
    assert started.import_id is not None
    if content in {"insights_denied", "later_insights_denied"}:
        failed_page = 0
        if content == "later_insights_denied":
            assert (await build().page(started.import_id, 0)).status.imported == 0
            failed_page = 1
        await RecentImportActivities(build).page(
            RecentImportPageInput(import_id=started.import_id, page_number=failed_page)
        )
        final_status = await build().status(creator, account)
        assert final_status.state == "completed"
        assert final_status.imported == 1
        assert not final_status.metrics_available
        assert final_status.error == "insights_authorization_failure"
    else:
        final = await build().page(started.import_id, 0)
        for page_number in range(1, 3 if content == "reel_after_ten" else 1):
            final = await build().page(started.import_id, page_number)
        assert final.status.state == "completed"
        assert final.status.imported == (1 if content == "reel_after_ten" else 0)
        assert final.status.pages <= final.policy.max_pages
        assert final.status.imported <= final.policy.max_items
        if content in {"zero", "photos"}:
            # A subsequent ordinary import can discover newly published eligible content.
            responses.extend([reel, INSIGHTS])
            later = await build().start(creator, account)
            assert later.import_id is not None
            assert (await build().page(later.import_id, 0)).status.imported == 1
    async with db.sessions() as session:
        row = await session.get(SocialConnection, data.connection_id)
        assert row is not None and row.status == SocialConnectionStatus.ACTIVE
        assert (
            row.access_token_secret_ref == reference and row.authorization_generation == generation
        )


@pytest.mark.parametrize(
    "grants",
    [
        (),
        ("instagram_business_basic",),
        (
            "instagram_business_basic",
            "instagram_business_manage_insights",
        ),
    ],
)
async def test_activation_preserves_explicit_login_grants(
    isolated_migration_db: MigrationDatabase,
    grants: tuple[str, ...],
) -> None:
    db = isolated_migration_db
    data, vault, _ = await setup(db, grants)
    assert await CredentialUpgrade(vault, Provider(), db.sessions).run(data) == "active"  # type: ignore[arg-type]
    async with db.sessions() as session:
        row = await session.get(SocialConnection, data.connection_id)
        assert row is not None
        assert tuple(row.granted_scopes) == (
            grants
            or (
                "instagram_business_basic",
                "instagram_business_manage_insights",
            )
        )
