"""Real PostgreSQL ownership, atomic encrypted replacement and historical preservation."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.content.models import ContentItem, ContentKind
from app.identity import models as identity_models
from app.infrastructure.oauth_local import InMemoryOAuthStateStore
from app.infrastructure.persistence.browser_connections import (
    SqlAlchemyBrowserConnectionPersistence,
)
from app.infrastructure.persistence.runtime_state import VaultSecret
from app.infrastructure.persistence.social_connections import (
    SqlAlchemyConnectionUnitOfWork,
    SqlAlchemySocialConnectionRepository,
)
from app.infrastructure.persistence.social_content import SqlAlchemyIngestionUnitOfWork
from app.infrastructure.platforms.instagram.mock_connection import MockInstagramConnectionProvider
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.social.application.account_discovery import DiscoverConnectedSocialAccount
from app.social.application.account_discovery_dtos import DiscoveredProviderAccount
from app.social.application.browser_connections import (
    BrowserConnectionStatus,
    BrowserSocialConnections,
    ConnectionActor,
)
from app.social.application.connection_dtos import (
    AuthorizationResult,
    CompleteSocialConnectionInput,
    ProviderIdentity,
    StartSocialConnectionInput,
)
from app.social.application.connections import CompleteSocialConnection, StartSocialConnection
from app.social.application.errors import OAuthStateError, PersistenceConflictError
from app.social.models import (
    SocialAccount,
    SocialConnection,
    SocialPlatform,
)
from test_identity_integration import authenticate, signup
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
BASIC, INSIGHTS = "instagram_business_basic", "instagram_business_manage_insights"


class PrincipalProvider(MockInstagramConnectionProvider):
    def __init__(self, account_id: str, principal: ProviderIdentity) -> None:
        super().__init__("https://app.test", account_id)
        self.principal = principal
        self.resource = account_id

    async def exchange_code(
        self, authorization_code: str, redirect_uri: str
    ) -> AuthorizationResult:
        result = await super().exchange_code(authorization_code, redirect_uri)
        return replace(result, identity=self.principal, provider_account_id=self.resource)

    async def discover_account(self, access_token: str) -> DiscoveredProviderAccount:
        account = await super().discover_account(access_token)
        return replace(account, identity=self.principal, provider_account_id=self.resource)


async def setup(
    db: MigrationDatabase,
    email: str = "a@example.com",
    subject: str = "mock-subject",
    *,
    principal: ProviderIdentity | None = None,
):
    issued = await signup(db, email)
    actor_principal = await authenticate(db, issued)
    actor = ConnectionActor(
        user_id=issued.session.user_id,
        session_id=issued.session.id,
        creator_id=actor_principal.creator.id,
    )
    vault = PostgresEncryptedTokenVault("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=", db.sessions)
    persistence = SqlAlchemyBrowserConnectionPersistence(
        vault, basic_scope=BASIC, insights_scope=INSIGHTS, sessions=db.sessions
    )
    provider = PrincipalProvider(
        subject,
        principal
        or ProviderIdentity(subject_id=f"principal:{subject}", issuer="mock-instagram-app"),
    )
    states = InMemoryOAuthStateStore()
    service = BrowserSocialConnections(
        StartSocialConnection(provider, states, state_ttl=timedelta(minutes=5)),
        provider,
        provider,
        states,
        persistence,
        redirect_uri="https://app.test/connect/instagram/callback",
        basic_scope=BASIC,
        insights_scope=INSIGHTS,
    )
    return service, actor, vault, provider, persistence, issued


async def connect(
    service: BrowserSocialConnections,
    actor: ConnectionActor,
    provider: MockInstagramConnectionProvider,
) -> BrowserConnectionStatus:
    state = await service.start(actor)
    code = parse_qs(urlsplit(provider.consent(state.state)).query)["code"][0]
    return await service.complete(actor, state=state.state, code=code)


async def test_atomic_reconnect_generation_vault_retirement_and_history(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    service, actor, vault, provider, _, issued = await setup(db)
    first = await connect(service, actor, provider)
    assert first.state == "connected" and first.authorization_generation == 1
    assert first.social_account_id and first.connection_id
    async with db.sessions.begin() as session:
        original = await session.get(SocialConnection, first.connection_id)
        assert original and original.access_token_secret_ref
        account = await session.get(SocialAccount, first.social_account_id)
        assert account and account.external_account_id == "mock-subject"
        assert original.provider_subject_id == "principal:mock-subject"
        assert original.provider_issuer == "mock-instagram-app"
        assert original.social_account_id == account.id
        resolved = await SqlAlchemySocialConnectionRepository(
            session
        ).find_active_by_social_account(actor.creator_id, "instagram", account.id)
        assert resolved and resolved.id == original.id
        old_reference = original.access_token_secret_ref
        item = ContentItem(
            social_account_id=first.social_account_id,
            platform=SocialPlatform.INSTAGRAM,
            external_content_id="historical",
            kind=ContentKind.SHORT_VIDEO,
            raw_payload={},
            fetched_at=datetime.now(UTC),
        )
        session.add(item)
    second = await connect(service, actor, provider)
    assert (
        second.connection_id == first.connection_id
        and second.social_account_id == first.social_account_id
    )
    assert second.authorization_generation == 2 and second.connected_at == first.connected_at
    assert await vault.retrieve(old_reference) is None
    async with db.sessions() as session:
        current = await session.get(SocialConnection, first.connection_id)
        assert current and current.access_token_secret_ref != old_reference
        assert current.access_token_secret_ref
        assert await vault.retrieve(current.access_token_secret_ref) == "mock-provider-credential"
        secret = await session.get(VaultSecret, UUID(current.access_token_secret_ref))
        assert secret and b"mock-provider-credential" not in secret.ciphertext
        assert await session.scalar(select(func.count()).select_from(SocialAccount)) == 1
    # A fresh login/session reads the same owned account; OAuth from an old session cannot complete.
    from app.identity.application import IdentityService
    from app.infrastructure.persistence.identity import SqlAlchemyIdentityUnitOfWork

    old_principal = await authenticate(db, issued)
    async with SqlAlchemyIdentityUnitOfWork(db.sessions) as transaction:
        await IdentityService(transaction.identities).revoke_current_session(old_principal)
        renewed = await IdentityService(transaction.identities).issue_session(
            issued.session.user_id
        )
        await transaction.commit()
    logged_in = replace(actor, session_id=renewed.session.id)
    assert (await service.status(logged_in)).social_account_id == first.social_account_id
    before = await service.start(actor)
    disconnected = await service.disconnect(logged_in, first.connection_id)
    assert disconnected.state == "disconnected" and not disconnected.profile_access
    assert disconnected.authorization_generation == 3
    assert not disconnected.insights_access
    code = parse_qs(urlsplit(provider.consent(before.state)).query)["code"][0]
    with pytest.raises(OAuthStateError):
        await service.complete(actor, state=before.state, code=code)
    third = await connect(service, logged_in, provider)
    assert (
        third.social_account_id == first.social_account_id and third.authorization_generation == 4
    )
    async with db.sessions() as session:
        assert await session.get(ContentItem, item.id) is not None
        assert await session.scalar(select(func.count()).select_from(SocialAccount)) == 1


async def test_cross_creator_subject_collision_and_foreign_disconnect(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    service, actor, vault, provider, _, _ = await setup(db)
    original = await connect(service, actor, provider)
    foreign_service, foreign, _, foreign_provider, _, _ = await setup(db, "b@example.com")
    with pytest.raises(PersistenceConflictError, match="Account unavailable"):
        await connect(foreign_service, foreign, foreign_provider)
    assert original.connection_id
    with pytest.raises(OAuthStateError):
        await foreign_service.disconnect(foreign, original.connection_id)
    assert (await foreign_service.status(foreign)).state == "not_connected"
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(VaultSecret)) == 1
        record = await session.get(SocialConnection, original.connection_id)
        assert record and record.access_token_secret_ref
        assert await vault.retrieve(record.access_token_secret_ref) == "mock-provider-credential"
    assert (await service.status(actor)).state == "connected"


async def test_account_only_collision_prevents_connection_and_vault_creation(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    _, owner, _, _, _, _ = await setup(db)
    service, actor, _, provider, _, _ = await setup(db, "b@example.com")
    async with db.sessions.begin() as session:
        session.add(
            SocialAccount(
                creator_id=owner.creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id="mock-subject",
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
        )
    with pytest.raises(PersistenceConflictError):
        await connect(service, actor, provider)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(SocialConnection)) == 0
        assert await session.scalar(select(func.count()).select_from(VaultSecret)) == 0


async def test_vault_replacement_failure_rolls_back_account_and_authorization(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    service, actor, vault, provider, _, _ = await setup(db)
    original = await connect(service, actor, provider)
    async with db.sessions() as session:
        row = await session.get(SocialConnection, original.connection_id)
        assert row and row.access_token_secret_ref
        reference = row.access_token_secret_ref

    async def failed(session: AsyncSession, secret: str) -> str:
        await original_store(session, secret)
        raise RuntimeError("injected safe failure")

    original_store = vault.store_in_session
    monkeypatch.setattr(vault, "store_in_session", failed)
    with pytest.raises(RuntimeError, match="injected"):
        await connect(service, actor, provider)
    assert await service.status(actor) == original
    assert await vault.retrieve(reference) == "mock-provider-credential"
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(VaultSecret)) == 1


async def test_session_revoked_during_provider_call_cannot_persist(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    service, actor, _, provider, _, _ = await setup(db)
    exchange = provider.exchange_code

    async def revoke(code: str, redirect: str):
        result = await exchange(code, redirect)
        async with db.sessions.begin() as session:
            await session.execute(
                update(identity_models.UserSession)
                .where(identity_models.UserSession.id == actor.session_id)
                .values(revoked_at=datetime.now(UTC))
            )
        return result

    monkeypatch.setattr(provider, "exchange_code", revoke)
    with pytest.raises(OAuthStateError):
        await connect(service, actor, provider)
    async with db.sessions() as session:
        for model in (SocialAccount, SocialConnection, VaultSecret):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_two_authorizations_cannot_overwrite_latest_generation(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    service, actor, _, provider, _, _ = await setup(db)
    starts = [await service.start(actor) for _ in range(2)]
    codes = [parse_qs(urlsplit(provider.consent(start.state)).query)["code"][0] for start in starts]
    results = await asyncio.gather(
        *(
            service.complete(actor, state=start.state, code=code)
            for start, code in zip(starts, codes, strict=True)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(item, BrowserConnectionStatus) for item in results) == 1
    assert sum(isinstance(item, OAuthStateError) for item in results) == 1
    assert (await service.status(actor)).authorization_generation == 1


async def test_missing_insights_and_expiry_are_safe_read_only_projections(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_migration_db
    service, actor, _, provider, _, _ = await setup(db)
    exchange = provider.exchange_code

    async def basic_only(code: str, redirect: str):
        result = await exchange(code, redirect)
        return replace(result, tokens=replace(result.tokens, granted_scopes=(BASIC,)))

    monkeypatch.setattr(provider, "exchange_code", basic_only)
    incomplete = await connect(service, actor, provider)
    assert incomplete.state == "permission_incomplete"
    assert incomplete.profile_access and not incomplete.insights_access
    async with db.sessions.begin() as session:
        await session.execute(
            update(SocialConnection)
            .where(SocialConnection.id == incomplete.connection_id)
            .values(access_token_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    async with db.sessions() as session:
        original = await session.get(SocialConnection, incomplete.connection_id)
        assert original is not None
        updated_at, generation = original.updated_at, original.authorization_generation
    for _ in range(2):
        expired = await service.status(actor)
        assert expired.state == "reconnect_required" and expired.reconnect_required
        assert not expired.profile_access and not expired.insights_access
    async with db.sessions() as session:
        original = await session.get(SocialConnection, incomplete.connection_id)
        assert original is not None and original.status.value == "active"
        assert original.updated_at == updated_at and original.authorization_generation == generation


async def test_principal_migration_roundtrip_and_populated_downgrade_guard(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from alembic import command

    from test_media_analysis_artifacts_integration import alembic_config, migration_url

    db = isolated_migration_db
    service, actor, _, provider, _, _ = await setup(db)
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0039_minimal_onboarding")
        command.upgrade(alembic_config(), "head")
    first = await connect(service, actor, provider)
    restored = await service.status(actor)
    assert restored.connection_id == first.connection_id and restored.authorization_generation == 1
    await connect(service, actor, provider)
    # The newer credential-history guard can reject before the principal guard.
    with (
        migration_url(db.url),
        pytest.raises(RuntimeError, match="cannot discard (namespaced|credential lifecycle)"),
    ):
        command.downgrade(alembic_config(), "0039_minimal_onboarding")
    assert (await service.status(actor)).authorization_generation == 2


@pytest.mark.parametrize(
    "resource,issuer,allowed",
    [
        ("other-account", "other-app", True),
        ("other-account", "mock-instagram-app", False),
        ("mock-subject", "other-app", False),
    ],
)
async def test_namespace_and_resource_ownership_are_independent(
    isolated_migration_db: MigrationDatabase, resource: str, issuer: str, allowed: bool
) -> None:
    db = isolated_migration_db
    service, actor, _, provider, _, _ = await setup(db)
    original = await connect(service, actor, provider)
    foreign_service, foreign, _, foreign_provider, _, _ = await setup(
        db,
        "b@example.com",
        resource,
        principal=ProviderIdentity(subject_id=provider.principal.subject_id, issuer=issuer),
    )
    if allowed:
        other = await connect(foreign_service, foreign, foreign_provider)
        assert other.social_account_id != original.social_account_id
    else:
        with pytest.raises(PersistenceConflictError, match="Account unavailable"):
            await connect(foreign_service, foreign, foreign_provider)
        assert (await foreign_service.status(foreign)).state == "not_connected"
        async with db.sessions() as session:
            assert await session.scalar(select(func.count()).select_from(VaultSecret)) == 1
    assert await service.status(actor) == original


@pytest.mark.parametrize("change", ["subject", "issuer", "resource"])
async def test_reconnect_cannot_change_principal_or_linked_resource(
    isolated_migration_db: MigrationDatabase, change: str
) -> None:
    db = isolated_migration_db
    service, actor, _, provider, _, _ = await setup(db)
    original = await connect(service, actor, provider)
    if change == "resource":
        provider.resource = "other-account"
    elif change == "subject":
        provider.principal = replace(provider.principal, subject_id="other-principal")
    else:
        provider.principal = replace(provider.principal, issuer="other-app")
    with pytest.raises(PersistenceConflictError, match="Account unavailable"):
        await connect(service, actor, provider)
    assert await service.status(actor) == original
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(SocialAccount)) == 1
        assert await session.scalar(select(func.count()).select_from(VaultSecret)) == 1


async def test_database_rejects_foreign_account_relationship(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    service, actor, _, provider, _, _ = await setup(db)
    original = await connect(service, actor, provider)
    _, foreign, _, _, _, _ = await setup(db, "b@example.com", "other-account")
    foreign_account_id = uuid4()
    async with db.sessions.begin() as session:
        session.add(
            SocialAccount(
                id=foreign_account_id,
                creator_id=foreign.creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id="unlinked-foreign-resource",
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
        )
    with pytest.raises(IntegrityError, match="connection_owned_account"):
        async with db.sessions.begin() as session:
            await session.execute(
                update(SocialConnection)
                .where(SocialConnection.id == original.connection_id)
                .values(social_account_id=foreign_account_id)
            )
    assert await service.status(actor) == original


async def test_legacy_migration_does_not_infer_or_rewrite_account_identity(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from alembic import command

    from test_media_analysis_artifacts_integration import alembic_config, migration_url

    db = isolated_migration_db
    service, actor, vault, provider, _, _ = await setup(db)
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0040_connection_generation")
    connection_id, account_id = uuid4(), uuid4()
    async with db.sessions.begin() as session:
        # This fixture deliberately targets 0040, before the 0061 namespace column.
        await session.execute(
            text(
                "INSERT INTO social_accounts (id, creator_id, platform, external_account_id, "
                "raw_payload, fetched_at) VALUES "
                "(:id, :creator, 'instagram', :subject, '{}', now())"
            ),
            {
                "id": account_id,
                "creator": actor.creator_id,
                "subject": provider.principal.subject_id,
            },
        )
        await session.execute(
            text(
                "INSERT INTO social_connections (id, creator_id, provider, provider_subject_id, "
                "status, granted_scopes) "
                "VALUES (:id, :creator, 'instagram', :subject, 'active', '[]')"
            ),
            {
                "id": connection_id,
                "creator": actor.creator_id,
                "subject": provider.principal.subject_id,
            },
        )
    with migration_url(db.url):
        command.upgrade(alembic_config(), "head")
    async with db.sessions() as session:
        row = await session.get(SocialConnection, connection_id)
        assert row and row.provider_issuer is None and row.social_account_id is None
    legacy = await service.status(actor)
    assert legacy.state == "reconnect_required" and legacy.social_account_id is None
    async with db.sessions() as session:
        repository = SqlAlchemySocialConnectionRepository(session)
        record = await repository.find_by_id(connection_id)
        assert record is not None
        with pytest.raises(PersistenceConflictError, match="unavailable"):
            await repository.link_account(record, account_id)
        await session.rollback()
    reference = await vault.store("legacy-credential")
    async with db.sessions.begin() as session:
        await session.execute(
            update(SocialConnection)
            .where(SocialConnection.id == connection_id)
            .values(
                social_account_id=account_id,
                access_token_secret_ref=reference,
                granted_scopes=[BASIC, INSIGHTS],
            )
        )
    forged = await service.status(actor)
    assert forged.state == "reconnect_required"
    assert not forged.profile_access and not forged.insights_access
    async with db.sessions.begin() as session:
        assert (
            await SqlAlchemySocialConnectionRepository(session).find_active_by_social_account(
                actor.creator_id, "instagram", account_id
            )
            is None
        )
        # Restore the migration's unlinked row for verified reauthorization below.
        await session.execute(
            update(SocialConnection)
            .where(SocialConnection.id == connection_id)
            .values(social_account_id=None)
        )
    verified = await connect(service, actor, provider)
    assert verified.connection_id == connection_id
    assert verified.social_account_id != account_id
    assert verified.authorization_generation == 2
    async with db.sessions() as session:
        historical = await session.get(SocialAccount, account_id)
        assert historical and historical.external_account_id == provider.principal.subject_id
        assert await session.scalar(select(func.count()).select_from(SocialAccount)) == 2


async def test_generation_downgrade_guard_remains_at_revision_0040(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from alembic import command

    from test_media_analysis_artifacts_integration import alembic_config, migration_url

    db = isolated_migration_db
    _, actor, _, _, _, _ = await setup(db)
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0040_connection_generation")
    async with db.sessions.begin() as session:
        await session.execute(
            text(
                "INSERT INTO social_connections (id, creator_id, provider, provider_subject_id, "
                "status, granted_scopes, authorization_generation) "
                "VALUES (:id, :creator, 'instagram', 'legacy', 'active', '[]', 2)"
            ),
            {"id": uuid4(), "creator": actor.creator_id},
        )
    with migration_url(db.url), pytest.raises(RuntimeError, match="cannot discard authorization"):
        command.downgrade(alembic_config(), "0039_minimal_onboarding")


async def test_connected_discovery_links_resource_and_rejects_stale_authorization(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    _, actor, vault, provider, _, _ = await setup(db)
    reference = await vault.store("mock-provider-credential")
    async with db.sessions.begin() as session:
        repository = SqlAlchemySocialConnectionRepository(session)
        connection = await repository.create_active(
            creator_id=actor.creator_id,
            provider="instagram",
            provider_subject_id=provider.principal.subject_id,
            provider_issuer=provider.principal.issuer,
            granted_scopes=(BASIC,),
            access_token_secret_ref=reference,
            refresh_token_secret_ref=None,
            access_token_expires_at=None,
            refresh_token_expires_at=None,
        )
    discovery = DiscoverConnectedSocialAccount(
        vault, provider, SqlAlchemyIngestionUnitOfWork(db.sessions)
    )
    result = await discovery.execute(connection)
    assert result.social_account.provider_account_id == "mock-subject"
    async with db.sessions.begin() as session:
        row = await session.get(SocialConnection, connection.id)
        assert row and row.social_account_id == result.social_account.id
        await session.execute(
            update(SocialConnection)
            .where(SocialConnection.id == connection.id)
            .values(authorization_generation=2)
        )
    provider.resource = "changed-resource"
    with pytest.raises(PersistenceConflictError, match="Social connection unavailable"):
        await discovery.execute(connection)
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(SocialAccount)) == 1


@pytest.mark.parametrize(
    ("change", "bind_connection"),
    [
        (None, True),
        (None, False),
        ("resource", True),
        ("resource", False),
        ("subject", True),
        ("issuer", True),
        ("unlinked", True),
        ("unlinked", False),
        ("owner", True),
    ],
)
async def test_retained_completion_validates_link_before_replacing_credentials(
    isolated_migration_db: MigrationDatabase, change: str | None, bind_connection: bool
) -> None:
    db = isolated_migration_db
    service, actor, vault, provider, _, _ = await setup(db)
    first = await connect(service, actor, provider)
    if change == "unlinked":
        async with db.sessions.begin() as session:
            await session.execute(
                update(SocialConnection)
                .where(SocialConnection.id == first.connection_id)
                .values(social_account_id=None)
            )
    async with db.sessions() as session:
        before_connection = dict(
            (await session.execute(select(SocialConnection.__table__))).mappings().one()
        )
        before_account = dict(
            (await session.execute(select(SocialAccount.__table__))).mappings().one()
        )
        before_vault = [
            dict(row) for row in (await session.execute(select(VaultSecret.__table__))).mappings()
        ]
    old_reference = before_connection["access_token_secret_ref"]
    assert isinstance(old_reference, str)
    old_token = await vault.retrieve(old_reference)
    assert old_token is not None
    if change == "resource":
        provider.resource = "other-resource"
    elif change == "subject":
        provider.principal = replace(provider.principal, subject_id="other-principal")
    elif change == "issuer":
        provider.principal = replace(provider.principal, issuer="other-app")
    states = InMemoryOAuthStateStore()
    started = await StartSocialConnection(provider, states, state_ttl=timedelta(minutes=5)).execute(
        StartSocialConnectionInput(
            creator_id=uuid4() if change == "owner" else actor.creator_id,
            provider="instagram",
            redirect_uri="https://app.test/connect/instagram/callback",
            scopes=(BASIC, INSIGHTS),
            connection_id=first.connection_id if bind_connection else None,
        )
    )
    code = parse_qs(urlsplit(provider.consent(started.state)).query)["code"][0]
    complete = CompleteSocialConnection(
        provider, states, vault, SqlAlchemyConnectionUnitOfWork(db.sessions)
    )
    data = CompleteSocialConnectionInput(
        provider="instagram", state=started.state, authorization_code=code
    )
    if change is None:
        replaced = await complete.execute(data)
        assert replaced.social_account_id == first.social_account_id
        assert replaced.authorization_generation == first.authorization_generation + 1
        assert replaced.access_token_secret_ref != old_reference
        assert await vault.retrieve(old_reference) is None
        assert replaced.access_token_secret_ref is not None
        assert await vault.retrieve(replaced.access_token_secret_ref) is not None
        assert (await service.status(actor)).state == "connected"
    else:
        with pytest.raises(OAuthStateError, match="unavailable"):
            await complete.execute(data)
        async with db.sessions() as session:
            after_connection = dict(
                (await session.execute(select(SocialConnection.__table__))).mappings().one()
            )
            after_account = dict(
                (await session.execute(select(SocialAccount.__table__))).mappings().one()
            )
            after_vault = [
                dict(row)
                for row in (await session.execute(select(VaultSecret.__table__))).mappings()
            ]
        assert after_connection == before_connection
        assert after_account == before_account
        assert after_vault == before_vault
        assert await vault.retrieve(old_reference) == old_token


async def test_oauth_receipt_is_exact_session_and_generation_fenced(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from hashlib import sha256

    db = isolated_migration_db
    service, actor, _, provider, persistence, _ = await setup(db)
    first = await service.start(actor)
    proof = sha256(first.state.encode()).hexdigest()
    callback = provider.consent(first.state)
    code = parse_qs(urlsplit(callback).query)["code"][0]
    completed = await service.complete(actor, state=first.state, code=code)
    assert (await persistence.reconcile(actor, "instagram", proof))["operation_confirmed"] is True
    assert (await persistence.reconcile(actor, "instagram", "0" * 64))[
        "operation_confirmed"
    ] is False
    assert (await persistence.reconcile(replace(actor, session_id=uuid4()), "instagram", proof))[
        "operation_confirmed"
    ] is False
    with pytest.raises(OAuthStateError):
        await service.complete(actor, state=first.state, code=code)
    # Another successful tab supersedes this receipt without creating another account.
    again = await connect(service, actor, provider)
    assert again.social_account_id == completed.social_account_id
    assert again.connection_id == completed.connection_id
    assert again.authorization_generation == completed.authorization_generation + 1
    assert (await persistence.reconcile(actor, "instagram", proof))["operation_confirmed"] is False
