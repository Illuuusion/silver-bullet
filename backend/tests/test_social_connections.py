from __future__ import annotations

import asyncio
import os
from collections.abc import Coroutine
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select

from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.oauth_local import InMemoryOAuthStateStore, InMemoryTokenVault
from app.infrastructure.persistence.social_connections import SqlAlchemyConnectionUnitOfWork
from app.social.application.connection_dtos import (
    AuthorizationRequest,
    AuthorizationResult,
    CompleteSocialConnectionInput,
    ConnectionRecord,
    DisconnectSocialConnectionInput,
    ProviderIdentity,
    StartSocialConnectionInput,
    TokenSet,
)
from app.social.application.connections import (
    CompleteSocialConnection,
    DisconnectSocialConnection,
    StartSocialConnection,
)
from app.social.application.errors import PersistenceConflictError
from app.social.models import SocialConnection


@dataclass(frozen=True)
class FakeAuthorizationUrl:
    url: str


class FakeOAuthProvider:
    provider = "instagram"

    def __init__(self) -> None:
        self.revoked: list[str] = []

    async def build_authorization_request(
        self, request: AuthorizationRequest
    ) -> FakeAuthorizationUrl:
        return FakeAuthorizationUrl(f"https://example.test/authorize?state={request.state}")

    async def exchange_code(
        self, authorization_code: str, redirect_uri: str
    ) -> AuthorizationResult:
        assert redirect_uri == "https://app.test/callback"
        return AuthorizationResult(
            identity=ProviderIdentity(subject_id="provider-subject-1", issuer="test-app"),
            provider_account_id="account-resource-1",
            tokens=TokenSet(
                access_token="access-token-not-in-database",
                refresh_token="refresh-token-not-in-database",
                granted_scopes=("read_content",),
                access_token_expires_at=None,
                refresh_token_expires_at=None,
            ),
        )

    async def refresh_token(self, refresh_token: str) -> AuthorizationResult:
        raise AssertionError("not used by this slice")

    async def revoke(self, access_token: str) -> None:
        self.revoked.append(access_token)


class FakeConnectionRepository:
    def __init__(self) -> None:
        self.items: dict[UUID, ConnectionRecord] = {}

    async def find_by_id(self, connection_id: UUID) -> ConnectionRecord | None:
        return self.items.get(connection_id)

    async def find_by_provider_subject(
        self, provider: str, provider_subject_id: str, provider_issuer: str | None = None
    ) -> ConnectionRecord | None:
        return next(
            (
                item
                for item in self.items.values()
                if item.provider == provider
                and item.provider_subject_id == provider_subject_id
                and item.provider_issuer == provider_issuer
            ),
            None,
        )

    async def create_active(self, **kwargs: object) -> ConnectionRecord:
        record = ConnectionRecord(
            id=uuid4(),
            creator_id=kwargs["creator_id"],  # type: ignore[arg-type]
            provider=kwargs["provider"],  # type: ignore[arg-type]
            provider_subject_id=kwargs["provider_subject_id"],  # type: ignore[arg-type]
            provider_issuer=kwargs.get("provider_issuer"),  # type: ignore[arg-type]
            status="active",
            granted_scopes=kwargs["granted_scopes"],  # type: ignore[arg-type]
            access_token_secret_ref=kwargs["access_token_secret_ref"],  # type: ignore[arg-type]
            refresh_token_secret_ref=kwargs["refresh_token_secret_ref"],  # type: ignore[arg-type]
        )
        self.items[record.id] = record
        return record

    async def activate(self, connection_id: UUID, **kwargs: object) -> ConnectionRecord:
        old = self.items[connection_id]
        record = ConnectionRecord(
            id=old.id,
            creator_id=old.creator_id,
            provider=old.provider,
            provider_subject_id=old.provider_subject_id,
            provider_issuer=old.provider_issuer,
            social_account_id=old.social_account_id,
            status="active",
            granted_scopes=kwargs["granted_scopes"],  # type: ignore[arg-type]
            access_token_secret_ref=kwargs["access_token_secret_ref"],  # type: ignore[arg-type]
            refresh_token_secret_ref=kwargs["refresh_token_secret_ref"],  # type: ignore[arg-type]
        )
        self.items[connection_id] = record
        return record

    async def link_account(self, connection: ConnectionRecord, social_account_id: UUID) -> None:
        self.items[connection.id] = replace(connection, social_account_id=social_account_id)

    async def linked_account_identity(self, connection: ConnectionRecord) -> str | None:
        return "account-resource-1" if connection.social_account_id else None

    async def disconnect(self, connection_id: UUID) -> ConnectionRecord:
        old = self.items[connection_id]
        record = ConnectionRecord(
            id=old.id,
            creator_id=old.creator_id,
            provider=old.provider,
            provider_subject_id=old.provider_subject_id,
            provider_issuer=old.provider_issuer,
            social_account_id=old.social_account_id,
            status="disconnected",
            granted_scopes=old.granted_scopes,
            access_token_secret_ref=None,
            refresh_token_secret_ref=None,
        )
        self.items[connection_id] = record
        return record


class FakeConnectionUnitOfWork:
    def __init__(self) -> None:
        self.connections = FakeConnectionRepository()
        self.rollback_count = 0
        self.fail_commit = False
        self._snapshot: dict[UUID, ConnectionRecord] = {}

    async def __aenter__(self) -> FakeConnectionUnitOfWork:
        self._snapshot = deepcopy(self.connections.items)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is not None:
            await self.rollback()

    async def commit(self) -> None:
        if self.fail_commit:
            raise PersistenceConflictError("simulated database failure")

    async def rollback(self) -> None:
        self.rollback_count += 1
        self.connections.items = deepcopy(self._snapshot)


def run[ResultT](coroutine: Coroutine[object, object, ResultT]) -> ResultT:
    return asyncio.run(coroutine)


def start_input(creator_id: UUID) -> StartSocialConnectionInput:
    return StartSocialConnectionInput(
        creator_id=creator_id,
        provider="instagram",
        redirect_uri="https://app.test/callback",
        scopes=("read_content",),
    )


def test_oauth_state_expires_and_is_single_use() -> None:
    store = InMemoryOAuthStateStore()
    creator_id = uuid4()
    started = run(
        StartSocialConnection(FakeOAuthProvider(), store, state_ttl=timedelta(minutes=5)).execute(
            start_input(creator_id)
        )
    )
    consumed = run(store.consume(started.state, now=datetime.now(UTC)))
    assert consumed is not None
    assert run(store.consume(started.state, now=datetime.now(UTC))) is None

    expired = run(
        StartSocialConnection(FakeOAuthProvider(), store, state_ttl=timedelta(seconds=-1)).execute(
            start_input(creator_id)
        )
    )
    assert run(store.consume(expired.state, now=datetime.now(UTC))) is None


def test_completion_persists_secret_references_and_is_idempotent() -> None:
    provider = FakeOAuthProvider()
    states = InMemoryOAuthStateStore()
    vault = InMemoryTokenVault()
    uow = FakeConnectionUnitOfWork()
    start = StartSocialConnection(provider, states, state_ttl=timedelta(minutes=5))
    complete = CompleteSocialConnection(provider, states, vault, uow)
    creator_id = uuid4()

    first_state = run(start.execute(start_input(creator_id)))
    first = run(
        complete.execute(
            CompleteSocialConnectionInput(
                provider="instagram", state=first_state.state, authorization_code="code"
            )
        )
    )
    second_state = run(start.execute(start_input(creator_id)))
    run(uow.connections.link_account(first, uuid4()))
    second = run(
        complete.execute(
            CompleteSocialConnectionInput(
                provider="instagram", state=second_state.state, authorization_code="code"
            )
        )
    )

    assert first.id == second.id
    assert len(uow.connections.items) == 1
    assert first.access_token_secret_ref != "access-token-not-in-database"
    assert first.access_token_secret_ref is not None
    assert run(vault.retrieve(first.access_token_secret_ref)) is None
    assert second.access_token_secret_ref is not None
    assert run(vault.retrieve(second.access_token_secret_ref)) == "access-token-not-in-database"
    assert all("token-not" not in str(record) for record in uow.connections.items.values())


def test_disconnect_revokes_and_removes_local_secrets() -> None:
    provider = FakeOAuthProvider()
    states = InMemoryOAuthStateStore()
    vault = InMemoryTokenVault()
    uow = FakeConnectionUnitOfWork()
    creator_id = uuid4()
    start = StartSocialConnection(provider, states, state_ttl=timedelta(minutes=5))
    complete = CompleteSocialConnection(provider, states, vault, uow)
    started = run(start.execute(start_input(creator_id)))
    connection = run(
        complete.execute(
            CompleteSocialConnectionInput(
                provider="instagram", state=started.state, authorization_code="code"
            )
        )
    )
    run(uow.connections.link_account(connection, uuid4()))
    disconnected = run(
        DisconnectSocialConnection(provider, vault, uow).execute(
            DisconnectSocialConnectionInput(creator_id=creator_id, connection_id=connection.id)
        )
    )

    assert disconnected.status == "disconnected"
    assert provider.revoked == ["access-token-not-in-database"]
    assert connection.access_token_secret_ref is not None
    assert run(vault.retrieve(connection.access_token_secret_ref)) is None


def test_completion_rolls_back_and_deletes_staged_secrets() -> None:
    provider = FakeOAuthProvider()
    states = InMemoryOAuthStateStore()
    vault = InMemoryTokenVault()
    uow = FakeConnectionUnitOfWork()
    uow.fail_commit = True
    started = run(
        StartSocialConnection(provider, states, state_ttl=timedelta(minutes=5)).execute(
            start_input(uuid4())
        )
    )

    with pytest.raises(PersistenceConflictError):
        run(
            CompleteSocialConnection(provider, states, vault, uow).execute(
                CompleteSocialConnectionInput(
                    provider="instagram", state=started.state, authorization_code="code"
                )
            )
        )

    assert not uow.connections.items
    assert vault.is_empty


def test_application_oauth_code_has_no_instagram_import_or_type() -> None:
    application_directory = Path(__file__).parents[1] / "src" / "app" / "social" / "application"
    application_source = "\n".join(path.read_text() for path in application_directory.glob("*.py"))
    assert "instagram" not in application_source.lower()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_social_connection_persists_secret_references_against_postgres() -> None:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    creator_id = uuid4()
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Connection integration creator"))
        await session.commit()
    try:
        provider = FakeOAuthProvider()
        states = InMemoryOAuthStateStore()
        vault = InMemoryTokenVault()
        start = StartSocialConnection(provider, states, state_ttl=timedelta(minutes=5))
        complete = CompleteSocialConnection(
            provider, states, vault, SqlAlchemyConnectionUnitOfWork()
        )
        started = await start.execute(start_input(creator_id))
        connection = await complete.execute(
            CompleteSocialConnectionInput(
                provider="instagram", state=started.state, authorization_code="code"
            )
        )
        async with SessionLocal() as session:
            stored = await session.scalar(
                select(SocialConnection).where(SocialConnection.id == connection.id)
            )

        assert stored is not None
        assert stored.status.value == "active"
        assert stored.access_token_secret_ref == connection.access_token_secret_ref
        assert stored.access_token_secret_ref != "access-token-not-in-database"
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


def test_reconnect_rejects_foreign_creator_and_keeps_old_credential() -> None:
    from app.social.application.errors import OAuthStateError

    provider, states, vault = FakeOAuthProvider(), InMemoryOAuthStateStore(), InMemoryTokenVault()
    uow = FakeConnectionUnitOfWork()
    start = StartSocialConnection(provider, states, state_ttl=timedelta(minutes=5))
    complete = CompleteSocialConnection(provider, states, vault, uow)
    first = run(start.execute(start_input(uuid4())))
    original = run(
        complete.execute(
            CompleteSocialConnectionInput(
                provider="instagram", state=first.state, authorization_code="code"
            )
        )
    )
    foreign = run(start.execute(start_input(uuid4())))
    with pytest.raises(OAuthStateError):
        run(
            complete.execute(
                CompleteSocialConnectionInput(
                    provider="instagram", state=foreign.state, authorization_code="code"
                )
            )
        )
    assert uow.connections.items[original.id] == original
    assert original.access_token_secret_ref is not None
    assert run(vault.retrieve(original.access_token_secret_ref)) == "access-token-not-in-database"


def test_disconnect_legacy_connection_retires_locally_without_provider_credentials() -> None:
    provider, vault, uow = FakeOAuthProvider(), InMemoryTokenVault(), FakeConnectionUnitOfWork()
    reference = run(vault.store("legacy-credential"))
    legacy = ConnectionRecord(
        id=uuid4(),
        creator_id=uuid4(),
        provider="instagram",
        provider_subject_id="legacy-principal",
        provider_issuer=None,
        social_account_id=uuid4(),
        status="active",
        granted_scopes=(),
        access_token_secret_ref=reference,
        refresh_token_secret_ref=None,
    )
    uow.connections.items[legacy.id] = legacy
    disconnected = run(
        DisconnectSocialConnection(provider, vault, uow).execute(
            DisconnectSocialConnectionInput(creator_id=legacy.creator_id, connection_id=legacy.id)
        )
    )
    assert disconnected.status == "disconnected"
    assert not provider.revoked
    assert run(vault.retrieve(reference)) is None
