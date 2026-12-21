from __future__ import annotations

import asyncio
import os
from collections.abc import Coroutine
from copy import deepcopy
from datetime import UTC, datetime
from types import TracebackType
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select

from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.oauth_local import InMemoryTokenVault
from app.infrastructure.persistence.social_content import SqlAlchemyIngestionUnitOfWork
from app.social.application.account_discovery import DiscoverConnectedSocialAccount
from app.social.application.account_discovery_dtos import DiscoveredProviderAccount
from app.social.application.connection_dtos import ConnectionRecord, ProviderIdentity
from app.social.application.dtos import (
    NormalizedSocialAccount,
    ProviderPayloadInput,
    ProviderPayloadRecord,
    SocialAccountRecord,
)
from app.social.application.errors import AccountDiscoveryError, OAuthProviderError
from app.social.models import (
    ProviderPayload,
    SocialAccount,
    SocialConnection,
    SocialConnectionStatus,
    SocialPlatform,
)
from test_social_connections import FakeConnectionRepository

NOW = datetime(2026, 9, 6, tzinfo=UTC)


class FakeAccountProvider:
    provider = "instagram"

    def __init__(self, account: DiscoveredProviderAccount | Exception) -> None:
        self._account = account
        self.access_tokens: list[str] = []

    async def discover_account(self, access_token: str) -> DiscoveredProviderAccount:
        self.access_tokens.append(access_token)
        if isinstance(self._account, Exception):
            raise self._account
        return self._account

    def set_account(self, account: DiscoveredProviderAccount | Exception) -> None:
        self._account = account


class FakeSocialAccountRepository:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], SocialAccountRecord] = {}
        self.handles: dict[UUID, str | None] = {}
        self.display_names: dict[UUID, str | None] = {}
        self.account_types: dict[UUID, str | None] = {}

    async def find_by_provider_identity(
        self, provider: str, provider_account_id: str
    ) -> SocialAccountRecord | None:
        return self.items.get((provider, provider_account_id))

    async def create(self, data: NormalizedSocialAccount) -> SocialAccountRecord:
        record = SocialAccountRecord(
            id=uuid4(),
            creator_id=data.creator_id,
            provider=data.provider,
            provider_account_id=data.provider_account_id,
        )
        self.items[(record.provider, record.provider_account_id)] = record
        self._update_metadata(record.id, data)
        return record

    async def update(self, account_id: UUID, data: NormalizedSocialAccount) -> SocialAccountRecord:
        record = next(record for record in self.items.values() if record.id == account_id)
        self._update_metadata(account_id, data)
        return record

    def _update_metadata(self, account_id: UUID, data: NormalizedSocialAccount) -> None:
        if data.handle is not None:
            self.handles[account_id] = data.handle
        if data.display_name is not None:
            self.display_names[account_id] = data.display_name
        if data.account_type is not None:
            self.account_types[account_id] = data.account_type


class FakeProviderPayloadRepository:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str, str, str], ProviderPayloadRecord] = {}

    async def find_by_identity(self, data: ProviderPayloadInput) -> ProviderPayloadRecord | None:
        assert data.payload_sha256 is not None
        return self.items.get(
            (data.provider, data.resource_type, data.external_id, data.payload_sha256)
        )

    async def create(
        self,
        data: ProviderPayloadInput,
        social_account_id: UUID | None,
        content_item_id: UUID | None,
    ) -> ProviderPayloadRecord:
        assert data.payload_sha256 is not None
        record = ProviderPayloadRecord(
            id=uuid4(),
            provider=data.provider,
            resource_type=data.resource_type,
            external_id=data.external_id,
            payload_sha256=data.payload_sha256,
        )
        self.items[(data.provider, data.resource_type, data.external_id, data.payload_sha256)] = (
            record
        )
        return record


class FakeDiscoveryUnitOfWork:
    def __init__(self) -> None:
        self.connections = FakeConnectionRepository()
        self.social_accounts = FakeSocialAccountRepository()
        self.provider_payloads = FakeProviderPayloadRepository()
        self._snapshot: tuple[FakeSocialAccountRepository, FakeProviderPayloadRepository] | None = (
            None
        )

    async def __aenter__(self) -> FakeDiscoveryUnitOfWork:
        self._snapshot = deepcopy((self.social_accounts, self.provider_payloads))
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
        return None

    async def rollback(self) -> None:
        if self._snapshot is not None:
            self.social_accounts, self.provider_payloads = deepcopy(self._snapshot)


def run[ResultT](coroutine: Coroutine[object, object, ResultT]) -> ResultT:
    return asyncio.run(coroutine)


def test_discovery_persists_and_updates_a_canonical_account_idempotently() -> None:
    vault = InMemoryTokenVault()
    reference = run(vault.store("access-token"))
    uow = FakeDiscoveryUnitOfWork()
    provider = FakeAccountProvider(discovered_account())
    service = DiscoverConnectedSocialAccount(vault, provider, uow)

    owner = connection(access_token_secret_ref=reference)
    first = run(service.execute(owner))
    provider.set_account(discovered_account(handle="updated_creator", account_type="BUSINESS"))
    second = run(service.execute(owner))

    assert first.social_account.id == second.social_account.id
    assert len(uow.social_accounts.items) == 1
    assert uow.social_accounts.handles[first.social_account.id] == "updated_creator"
    assert uow.social_accounts.account_types[first.social_account.id] == "BUSINESS"
    assert len(uow.provider_payloads.items) == 2
    assert provider.access_tokens == ["access-token", "access-token"]


def test_discovery_rejects_missing_or_unavailable_vault_tokens() -> None:
    vault = InMemoryTokenVault()
    provider = FakeAccountProvider(discovered_account())
    uow = FakeDiscoveryUnitOfWork()
    service = DiscoverConnectedSocialAccount(vault, provider, uow)

    with pytest.raises(AccountDiscoveryError, match="missing_access_token"):
        run(service.execute(connection(access_token_secret_ref=None)))
    with pytest.raises(AccountDiscoveryError, match="access_token_unavailable"):
        run(service.execute(connection(access_token_secret_ref="missing-reference")))

    assert not provider.access_tokens


def test_discovery_keeps_provider_errors_sanitized() -> None:
    vault = InMemoryTokenVault()
    reference = run(vault.store("access-token-secret"))
    provider = FakeAccountProvider(OAuthProviderError("authentication_or_permission_failure"))
    service = DiscoverConnectedSocialAccount(vault, provider, FakeDiscoveryUnitOfWork())

    with pytest.raises(OAuthProviderError) as error:
        run(service.execute(connection(access_token_secret_ref=reference)))

    assert "access-token-secret" not in str(error.value)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_discovery_persists_canonical_account_against_postgres() -> None:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    creator_id = uuid4()
    provider_account_id = f"integration-{uuid4()}"
    vault = InMemoryTokenVault()
    reference = await vault.store("access-token")
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Discovery integration creator"))
        await session.commit()
    try:
        owner = connection(
            creator_id=creator_id, access_token_secret_ref=reference, subject=provider_account_id
        )
        async with SessionLocal.begin() as session:
            session.add(
                SocialConnection(
                    id=owner.id,
                    creator_id=creator_id,
                    provider=SocialPlatform.INSTAGRAM,
                    provider_subject_id=owner.provider_subject_id,
                    provider_issuer=owner.provider_issuer,
                    status=SocialConnectionStatus.ACTIVE,
                    access_token_secret_ref=reference,
                )
            )
        result = await DiscoverConnectedSocialAccount(
            vault,
            FakeAccountProvider(discovered_account(provider_account_id=provider_account_id)),
            SqlAlchemyIngestionUnitOfWork(),
        ).execute(owner)
        async with SessionLocal() as session:
            account = await session.get(SocialAccount, result.social_account.id)
            payloads = list(
                (
                    await session.scalars(
                        select(ProviderPayload).where(
                            ProviderPayload.social_account_id == result.social_account.id
                        )
                    )
                ).all()
            )

        assert account is not None
        assert account.external_account_id == provider_account_id
        assert account.account_type == "CREATOR"
        assert len(payloads) == 1
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


def discovered_account(
    *,
    provider_account_id: str = "17841400000000000",
    handle: str = "sanitized_creator",
    account_type: str = "CREATOR",
) -> DiscoveredProviderAccount:
    return DiscoveredProviderAccount(
        provider="instagram",
        provider_account_id=provider_account_id,
        identity=ProviderIdentity(subject_id=f"principal:{provider_account_id}", issuer="test-app"),
        handle=handle,
        display_name="Sanitized Creator",
        account_type=account_type,
        raw_payload={
            "id": provider_account_id,
            "username": handle,
            "name": "Sanitized Creator",
            "account_type": account_type,
        },
        provider_api_version="v25.0",
        fetched_at=NOW,
    )


def connection(
    *,
    creator_id: UUID | None = None,
    access_token_secret_ref: str | None,
    subject: str = "17841400000000000",
) -> ConnectionRecord:
    return ConnectionRecord(
        id=uuid4(),
        creator_id=creator_id or uuid4(),
        provider="instagram",
        provider_subject_id=f"principal:{subject}",
        provider_issuer="test-app",
        status="active",
        granted_scopes=("instagram_business_basic",),
        access_token_secret_ref=access_token_secret_ref,
        refresh_token_secret_ref=None,
    )


def test_discovery_rejects_foreign_account_without_updating_metadata() -> None:
    vault, uow = InMemoryTokenVault(), FakeDiscoveryUnitOfWork()
    reference = run(vault.store("access-token"))
    provider = FakeAccountProvider(discovered_account())
    service = DiscoverConnectedSocialAccount(vault, provider, uow)
    original = run(service.execute(connection(access_token_secret_ref=reference)))
    provider.set_account(discovered_account(handle="attacker"))
    with pytest.raises(AccountDiscoveryError, match="account_unavailable"):
        run(service.execute(connection(access_token_secret_ref=reference)))
    assert uow.social_accounts.handles[original.social_account.id] == "sanitized_creator"


def test_discovery_rejects_connection_subject_mismatch() -> None:
    vault = InMemoryTokenVault()
    reference = run(vault.store("access-token"))
    uow = FakeDiscoveryUnitOfWork()
    service = DiscoverConnectedSocialAccount(
        vault, FakeAccountProvider(discovered_account(provider_account_id="foreign")), uow
    )
    with pytest.raises(AccountDiscoveryError, match="identity_mismatch"):
        run(service.execute(connection(access_token_secret_ref=reference)))
    assert not uow.social_accounts.items
