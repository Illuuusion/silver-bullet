"""Real PostgreSQL login atomicity, ownership and namespace uniqueness."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.config import get_settings
from app.creators.models import Creator
from app.identity.application import IdentityService
from app.identity.contracts import AuthIdentity, IdentityConflict, IdentityProvider
from app.identity.instagram import InstagramSignupNotEnabled
from app.identity.models import AuthIdentity as IdentityRow
from app.identity.models import User, UserSession
from app.identity.security import digest
from app.infrastructure.persistence.browser_connections import (
    SqlAlchemyBrowserConnectionPersistence,
)
from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository
from app.infrastructure.persistence.instagram_auth import SqlAlchemyInstagramLoginPersistence
from app.infrastructure.persistence.legal import LegalEvidence
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.social.application.account_discovery_dtos import DiscoveredProviderAccount
from app.social.application.connection_dtos import AuthorizationResult, ProviderIdentity, TokenSet
from app.social.application.errors import PersistenceConflictError
from app.social.models import SocialAccount, SocialConnection
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def authorization(
    subject: str = "principal", resource: str = "resource", username: str = "original"
):
    identity = ProviderIdentity(subject_id=subject, issuer="app")
    result = AuthorizationResult(
        identity=identity,
        provider_account_id=resource,
        tokens=TokenSet(
            access_token="test-only-token",
            refresh_token=None,
            granted_scopes=("instagram_business_basic",),
            access_token_expires_at=None,
            refresh_token_expires_at=None,
        ),
    )
    account = DiscoveredProviderAccount(
        identifier_namespace="instagram-graph-user",
        provider="instagram",
        provider_account_id=resource,
        identity=identity,
        handle=username,
        display_name=None,
        account_type="BUSINESS",
        raw_payload={},
        provider_api_version="v25.0",
        fetched_at=datetime.now(UTC),
    )
    return result, account


def persistence(db: MigrationDatabase) -> SqlAlchemyInstagramLoginPersistence:
    import base64

    vault = PostgresEncryptedTokenVault(base64.urlsafe_b64encode(b"x" * 32).decode(), db.sessions)
    connections = SqlAlchemyBrowserConnectionPersistence(
        vault,
        basic_scope="instagram_business_basic",
        insights_scope="instagram_business_manage_insights",
        sessions=db.sessions,
    )
    return SqlAlchemyInstagramLoginPersistence(connections, db.sessions)


async def counts(db: MigrationDatabase) -> list[int | None]:
    async with db.sessions() as session:
        return [
            await session.scalar(select(func.count()).select_from(model))
            for model in (User, Creator, IdentityRow, UserSession, SocialAccount, SocialConnection)
        ]


async def test_unknown_subject_gate_writes_nothing(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    result, account = authorization()
    with pytest.raises(InstagramSignupNotEnabled):
        await persistence(db).complete(result, account, signup_enabled=False, previous_session="")
    assert await counts(db) == [0] * 6


async def test_team_login_issues_normal_sessions_without_legal_evidence(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    settings = get_settings().model_copy(
        update={
            "closed_team_test_enabled": True,
            "legal_onboarding_enabled": False,
            "creator_studio_multi_user_enabled": True,
        }
    )
    monkeypatch.setattr(
        "app.infrastructure.persistence.instagram_auth.get_settings", lambda: settings
    )
    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    store = persistence(db)
    first = await store.complete(*authorization(), signup_enabled=True, previous_session="")
    again = await store.complete(
        *authorization(), signup_enabled=True, previous_session=first.secret
    )
    other = await store.complete(
        *authorization(subject="other", resource="other-resource"),
        signup_enabled=True,
        previous_session="",
    )
    assert first.session.user_id == again.session.user_id != other.session.user_id
    assert not first.legal_required and not again.legal_required and not other.legal_required
    async with db.sessions() as session:
        service = IdentityService(SqlAlchemyIdentityRepository(session))
        assert (
            await service.authenticate_session(again.secret)
        ).principal.user.id == first.session.user_id
        assert await session.scalar(select(func.count()).select_from(LegalEvidence)) == 0


async def test_concurrent_first_signup_same_owner_and_rename_returns_same_user(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    result, account = authorization()
    store = persistence(db)
    sessions = await asyncio.gather(
        *(
            store.complete(result, account, signup_enabled=True, previous_session="")
            for _ in range(3)
        )
    )
    assert len({issued.session.user_id for issued in sessions}) == 1
    assert await counts(db) == [1, 1, 1, 3, 1, 1]
    renamed_result, renamed = authorization(username="renamed")
    issued = await store.complete(
        renamed_result, renamed, signup_enabled=False, previous_session=sessions[0].secret
    )
    assert issued.session.user_id == sessions[0].session.user_id
    async with db.sessions() as session:
        service = IdentityService(SqlAlchemyIdentityRepository(session))
        principal = await service.authenticate_session(issued.secret)
        assert principal.principal.user.id == issued.session.user_id
        row = await session.get(UserSession, issued.session.id)
        assert row is not None and row.secret_digest == digest("session", issued.secret)
        old = await session.get(UserSession, sessions[0].session.id)
        assert old is not None and old.revoked_at is not None
        await service.revoke_current_session(principal)
        await session.commit()
    async with db.sessions() as session:
        service = IdentityService(SqlAlchemyIdentityRepository(session))
        await service.revoke_all_sessions(issued.session.user_id)
        await session.commit()
    async with db.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(UserSession)
                .where(UserSession.revoked_at.is_(None))
            )
            == 0
        )


async def test_different_subject_never_aliases_or_takes_resource(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    store = persistence(db)
    first = await store.complete(*authorization(), signup_enabled=True, previous_session="")
    with pytest.raises(PersistenceConflictError):
        await store.complete(
            *authorization(subject="different"), signup_enabled=True, previous_session=""
        )
    assert await counts(db) == [1, 1, 1, 1, 1, 1]
    second = await store.complete(
        *authorization(subject="different", resource="other-resource"),
        signup_enabled=True,
        previous_session="",
    )
    assert first.session.user_id != second.session.user_id


async def test_namespace_unique_and_no_descriptive_email_merge(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    async with db.sessions() as session:
        repo = SqlAlchemyIdentityRepository(session)
        service = IdentityService(repo)
        user = await service.create_user()
        await service.create_owned_creator(user.id, "original")
        now = datetime.now(UTC)
        identity = AuthIdentity(
            uuid4(), user.id, IdentityProvider.INSTAGRAM, "app", "principal", None, now, now
        )
        await repo.create_identity(identity)
        await session.commit()
    with pytest.raises(IdentityConflict):
        async with db.sessions() as session:
            await SqlAlchemyIdentityRepository(session).create_identity(
                replace(identity, id=uuid4())
            )
    async with db.sessions() as session:
        await SqlAlchemyIdentityRepository(session).create_identity(
            replace(identity, id=uuid4(), issuer="another-app")
        )
        await session.commit()
    issued = await persistence(db).complete(
        *authorization(), signup_enabled=False, previous_session=""
    )
    assert issued.session.user_id == user.id


async def test_email_owner_is_never_merged_by_descriptive_name(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from test_identity_integration import signup

    db = isolated_migration_db
    email_session = await signup(db)
    instagram_session = await persistence(db).complete(
        *authorization(username="Creator"),
        signup_enabled=True,
        previous_session=email_session.secret,
    )
    assert instagram_session.session.user_id != email_session.session.user_id
    assert await counts(db) == [2, 2, 2, 2, 1, 1]


async def test_migration_preserves_email_and_guards_populated_downgrade(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from alembic import command

    from test_media_analysis_artifacts_integration import alembic_config, migration_url

    db = isolated_migration_db
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0048_decision_refresh")
        command.upgrade(alembic_config(), "head")
    await persistence(db).complete(*authorization(), signup_enabled=True, previous_session="")
    with migration_url(db.url), pytest.raises(RuntimeError, match="Cannot discard"):
        command.downgrade(alembic_config(), "0048_decision_refresh")


async def test_returning_identity_cannot_take_another_users_connected_resource(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    store = persistence(db)
    await store.complete(*authorization(), signup_enabled=True, previous_session="")
    await store.complete(
        *authorization(subject="other", resource="other-resource"),
        signup_enabled=True,
        previous_session="",
    )
    before = await counts(db)
    with pytest.raises(PersistenceConflictError):
        await store.complete(
            *authorization(resource="other-resource"), signup_enabled=False, previous_session=""
        )
    assert await counts(db) == before
    async with db.sessions() as session:
        identity = await session.scalar(
            select(IdentityRow).where(IdentityRow.subject == "principal")
        )
        assert identity is not None
        connection = await session.scalar(
            select(SocialConnection).where(SocialConnection.provider_subject_id == "principal")
        )
        assert connection is not None and connection.authorization_generation == 1
        resource = await session.get(SocialAccount, connection.social_account_id)
        assert resource is not None and resource.external_account_id == "resource"


async def test_returning_login_preserves_valid_durable_credentials(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from app.social.models import SocialConnectionStatus

    db = isolated_migration_db
    store = persistence(db)
    first = await store.complete(*authorization(), signup_enabled=True, previous_session="")
    assert first.connection_state == "requires_credential_upgrade"
    async with db.sessions() as session:
        connection = await session.scalar(select(SocialConnection))
        assert connection is not None
        # Fixture models a separately attested, unexpired durable authorization.
        connection.status = SocialConnectionStatus.ACTIVE
        connection.credential_kind = "long_lived"
        connection.credential_upgrade_state = None
        reference = connection.access_token_secret_ref
        generation = connection.authorization_generation
        await session.commit()
    second = await store.complete(
        *authorization(username="renamed"), signup_enabled=False, previous_session=first.secret
    )
    assert second.session.user_id == first.session.user_id
    assert second.connection_state == "permission_incomplete"
    async with db.sessions() as session:
        connection = await session.scalar(select(SocialConnection))
        assert connection is not None
        assert connection.status == SocialConnectionStatus.ACTIVE
        assert connection.access_token_secret_ref == reference
        assert connection.authorization_generation == generation
        account = await session.scalar(select(SocialAccount))
        identity = await session.scalar(select(IdentityRow))
        assert account is not None and account.external_account_id == "resource"
        assert identity is not None and identity.subject == "principal"
        assert account.handle == "renamed"
    assert await counts(db) == [1, 1, 1, 2, 1, 1]


async def test_incomplete_credentials_are_known_but_not_import_ready(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from app.social.application.connection_eligibility import is_verified_connection

    db = isolated_migration_db
    store = persistence(db)
    issued = await store.complete(*authorization(), signup_enabled=True, previous_session="")
    assert issued.connection_state == "requires_credential_upgrade"
    async with db.sessions() as session:
        row = await session.scalar(select(SocialConnection))
        assert row is not None
        assert row.access_token_secret_ref is not None
        from app.infrastructure.persistence.social_connections import connection_record

        assert not is_verified_connection(connection_record(row), account_relation_valid=True)


async def test_browser_new_returning_reload_logout_login_again(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from collections.abc import AsyncIterator
    from urllib.parse import parse_qs, urlsplit

    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.api.routes.auth_instagram import get_instagram_auth
    from app.api.routes.workspace import get_workspace
    from app.config import get_settings
    from app.identity.instagram import InstagramAuthentication
    from app.infrastructure.database import get_session
    from app.infrastructure.oauth_local import InMemoryOAuthStateStore
    from app.infrastructure.persistence.creator_workspace import GetCreatorWorkspace
    from app.infrastructure.platforms.instagram.oauth import (
        INSTAGRAM_REELS_INSIGHTS_SCOPES,
        InstagramLoginProvider,
        InstagramOAuthConfig,
    )
    from app.main import app
    from test_instagram_auth import settings, verified_real_settings
    from test_instagram_oauth_adapter import FakeInstagramHttpClient

    db = isolated_migration_db
    configured = settings(**(verified_real_settings() | {"instagram_contract_verified": False}))
    profile: dict[str, object] = {"id": "123", "user_id": "456", "username": "presentation"}
    responses: list[dict[str, object] | Exception] = [
        {
            "access_token": "test-only",
            "user_id": 123,
            "permissions": list(INSTAGRAM_REELS_INSIGHTS_SCOPES),
        },
        profile,
        profile,
    ] * 3
    provider = InstagramLoginProvider(
        InstagramOAuthConfig.from_settings(configured), FakeInstagramHttpClient(responses)
    )
    assert configured.web_origin is not None
    auth = InstagramAuthentication(
        provider,
        provider,
        InMemoryOAuthStateStore(),
        persistence(db),
        issuer="test-app-id",
        redirect_uri=configured.web_origin + "/connect/instagram/callback",
        scopes=INSTAGRAM_REELS_INSIGHTS_SCOPES,
        ttl_seconds=600,
        login_enabled=True,
        signup_enabled=True,
    )

    async def sessions() -> AsyncIterator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    app.dependency_overrides[get_settings] = lambda: configured
    app.dependency_overrides[get_instagram_auth] = lambda: auth
    app.dependency_overrides[get_session] = sessions
    app.dependency_overrides[get_workspace] = lambda: GetCreatorWorkspace(
        basic_scope=INSTAGRAM_REELS_INSIGHTS_SCOPES[0],
        insights_scope=INSTAGRAM_REELS_INSIGHTS_SCOPES[1],
        sessions=db.sessions,
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app), base_url="https://app.test"
        ) as browser:
            owner = None
            creator = None
            for _ in range(3):
                start = await browser.post(
                    "/api/v1/auth/instagram/start", headers={"Origin": "https://app.test"}
                )
                assert start.status_code == 200
                authorization_url: str = start.json()["authorization_url"]
                state = parse_qs(urlsplit(authorization_url).query)["state"][0]
                complete = await browser.post(
                    "/api/v1/auth/instagram/complete",
                    headers={"Origin": "https://app.test"},
                    json={"state": state, "code": "test-proof"},
                )
                assert complete.status_code == 200
                assert complete.json() == {
                    "authenticated": True,
                    "legal_required": False,
                    "instagram_connection": "requires_credential_upgrade",
                }
                current = await browser.get("/api/v1/auth/session")
                assert current.status_code == 200
                principal = current.json()
                owner = owner or principal["user_id"]
                creator = creator or principal["creator_id"]
                assert principal["user_id"] == owner and principal["creator_id"] == creator
                workspace = await browser.get("/api/v1/workspace/status")
                assert workspace.status_code == 200
                assert workspace.json()["state"] == "requires_credential_upgrade"
                assert workspace.json()["connection"]["social_account_id"] is not None
                assert workspace.json()["next_action"] == "wait_for_credential_upgrade"
                reload = await browser.get("/api/v1/auth/session")
                assert reload.status_code == 200 and reload.json()["user_id"] == owner
                assert (
                    await browser.post(
                        "/api/v1/auth/logout", headers={"Origin": "https://app.test"}
                    )
                ).status_code == 403
                logout = await browser.post(
                    "/api/v1/auth/logout",
                    headers={"Origin": "https://app.test", "X-CSRF-Token": principal["csrf_token"]},
                )
                assert logout.status_code == 204
                assert (await browser.get("/api/v1/auth/session")).status_code == 401
            assert await counts(db) == [1, 1, 1, 3, 1, 1]
            async with db.sessions() as session:
                identity = await session.scalar(select(IdentityRow))
                account = await session.scalar(select(SocialAccount))
                assert identity is not None and identity.subject == "123"
                assert account is not None and account.external_account_id == "456"
    finally:
        app.dependency_overrides.clear()
