from __future__ import annotations

import asyncio
import os
from collections.abc import Coroutine, Iterable
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select

from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.oauth_local import InMemoryTokenVault
from app.infrastructure.persistence.social_content import SqlAlchemyIngestionUnitOfWork
from app.social.application.connection_dtos import ConnectionRecord
from app.social.application.content_listing import ListAndPersistSocialAccountContentPage
from app.social.application.content_listing_dtos import (
    ContentPage,
    ListAndPersistSocialAccountContentPageInput,
    ProviderContentItem,
)
from app.social.application.dtos import (
    ContentItemRecord,
    NormalizedContentItem,
    ProviderPayloadInput,
    ProviderPayloadRecord,
    SocialAccountRecord,
)
from app.social.application.errors import ContentSyncError, PersistenceConflictError
from app.social.models import (
    ProviderPayload,
    SocialAccount,
    SocialConnection,
    SocialConnectionStatus,
    SocialPlatform,
)

NOW = datetime(2026, 9, 6, tzinfo=UTC)


class FakeContentProvider:
    provider = "instagram"

    def __init__(self, page: ContentPage | Exception) -> None:
        self.page = page
        self.calls: list[tuple[str, str, str | None, int | None]] = []

    async def list_content_page(
        self,
        access_token: str,
        provider_account_id: str,
        *,
        cursor: str | None,
        page_size: int | None,
    ) -> ContentPage:
        self.calls.append((access_token, provider_account_id, cursor, page_size))
        if isinstance(self.page, Exception):
            raise self.page
        return self.page


class FakeSocialAccounts:
    def __init__(self, account: SocialAccountRecord) -> None:
        self.account = account

    async def find_by_id(self, social_account_id: UUID) -> SocialAccountRecord | None:
        return self.account if social_account_id == self.account.id else None


class FakeConnections:
    def __init__(self, connection: ConnectionRecord | None) -> None:
        self.connection = connection

    async def find_active_by_social_account(
        self, creator_id: UUID, provider: str, social_account_id: UUID
    ) -> ConnectionRecord | None:
        if (
            self.connection is not None
            and self.connection.creator_id == creator_id
            and self.connection.provider == provider
            and self.connection.social_account_id == social_account_id
        ):
            return self.connection
        return None


class FakeContentItems:
    def __init__(self) -> None:
        self.items: dict[tuple[UUID, str], ContentItemRecord] = {}
        self.captions: dict[UUID, str | None] = {}
        self.published_at: dict[UUID, datetime | None] = {}

    async def find_by_provider_identity(
        self, social_account_id: UUID, provider_content_id: str
    ) -> ContentItemRecord | None:
        return self.items.get((social_account_id, provider_content_id))

    async def create(
        self, social_account_id: UUID, provider: str, data: NormalizedContentItem
    ) -> ContentItemRecord:
        record = ContentItemRecord(
            id=uuid4(),
            social_account_id=social_account_id,
            provider_content_id=data.provider_content_id,
        )
        self.items[(social_account_id, data.provider_content_id)] = record
        self.captions[record.id] = data.caption
        self.published_at[record.id] = data.published_at
        return record

    async def update(self, content_item_id: UUID, data: NormalizedContentItem) -> ContentItemRecord:
        record = next(item for item in self.items.values() if item.id == content_item_id)
        if data.caption is not None:
            self.captions[content_item_id] = data.caption
        if self.published_at[content_item_id] is None and data.published_at is not None:
            self.published_at[content_item_id] = data.published_at
        return record


class FakePayloads:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str, str, str], ProviderPayloadRecord] = {}
        self.owners: dict[UUID, tuple[UUID, UUID]] = {}
        self.fail_creation = False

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
        if self.fail_creation:
            raise PersistenceConflictError("simulated payload failure")
        assert data.payload_sha256 is not None
        assert social_account_id is not None
        assert content_item_id is not None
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
        self.owners[record.id] = (social_account_id, content_item_id)
        return record


class FakeContentMediaReferences:
    def __init__(self) -> None:
        self.references: set[tuple[UUID, str, str]] = set()
        self.locked_slots: list[tuple[UUID, str]] = []

    async def acquire_reference_slots(self, slots: Iterable[tuple[UUID, str]]) -> None:
        self.locked_slots.extend(slots)

    async def upsert_reference(
        self,
        content_item_id: UUID,
        media_kind: str,
        source_url: str,
        *,
        slot_lock_held: bool = False,
        acquire: bool = True,
    ) -> None:
        assert slot_lock_held
        self.references.add((content_item_id, media_kind, source_url))


class FakeContentSyncUnitOfWork:
    def __init__(self, account: SocialAccountRecord, connection: ConnectionRecord | None) -> None:
        self.social_accounts = FakeSocialAccounts(account)
        self.connections = FakeConnections(connection)
        self.content_items = FakeContentItems()
        self.provider_payloads = FakePayloads()
        self.content_media_references = FakeContentMediaReferences()
        self.commit_count = 0
        self.rollback_count = 0
        self._snapshot: tuple[FakeContentItems, FakePayloads, int] | None = None

    async def __aenter__(self) -> FakeContentSyncUnitOfWork:
        self._snapshot = deepcopy((self.content_items, self.provider_payloads, self.commit_count))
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
        self.commit_count += 1

    async def rollback(self) -> None:
        self.rollback_count += 1
        if self._snapshot is not None:
            self.content_items, self.provider_payloads, self.commit_count = deepcopy(self._snapshot)


def test_page_sync_persists_reels_idempotently_and_updates_metadata() -> None:
    account = social_account()
    connection = active_connection(account)
    vault = InMemoryTokenVault()
    reference = run(vault.store("access-token"))
    connection = replace(connection, access_token_secret_ref=reference)
    uow = FakeContentSyncUnitOfWork(account, connection)
    provider = FakeContentProvider(ContentPage(items=(provider_item(),), next_cursor="after-1"))
    service = ListAndPersistSocialAccountContentPage(vault, provider, uow)
    command = sync_input(account)

    first = run(service.execute(command))
    provider.page = ContentPage(
        items=(
            provider_item(
                caption="Updated caption",
                payload={"id": "reel-1", "caption": "Updated"},
            ),
        ),
        next_cursor=None,
    )
    second = run(service.execute(command))

    assert first.created_count == 1
    assert first.updated_count == 0
    assert first.next_cursor == "after-1"
    assert second.created_count == 0
    assert second.updated_count == 1
    assert len(uow.content_items.items) == 1
    assert uow.content_items.captions[first.content_items[0].id] == "Updated caption"
    assert len(uow.provider_payloads.items) == 2
    assert provider.calls == [
        ("access-token", "17841400000000000", None, 25),
        ("access-token", "17841400000000000", None, 25),
    ]


def test_page_sync_creates_one_referenced_video_asset_for_a_provider_media_url() -> None:
    account = social_account()
    vault = InMemoryTokenVault()
    reference = run(vault.store("access-token"))
    connection = replace(active_connection(account), access_token_secret_ref=reference)
    uow = FakeContentSyncUnitOfWork(account, connection)
    item = provider_item(media_url="https://cdn.example/reel.mp4?signature=private")
    service = ListAndPersistSocialAccountContentPage(
        vault, FakeContentProvider(ContentPage(items=(item,), next_cursor=None)), uow
    )

    result = run(service.execute(sync_input(account)))
    assert uow.content_media_references.references == {
        (result.content_items[0].id, "video", "https://cdn.example/reel.mp4?signature=private")
    }


def test_page_sync_rejects_wrong_owner_missing_token_and_rolls_back() -> None:
    account = social_account()
    active = active_connection(account)
    vault = InMemoryTokenVault()
    uow = FakeContentSyncUnitOfWork(account, active)
    service = ListAndPersistSocialAccountContentPage(
        vault, FakeContentProvider(ContentPage(items=(provider_item(),), next_cursor=None)), uow
    )

    with pytest.raises(ContentSyncError, match="social_account_not_owned"):
        run(service.execute(sync_input(account, creator_id=uuid4())))
    with pytest.raises(ContentSyncError, match="missing_access_token"):
        run(service.execute(sync_input(account)))

    reference = run(vault.store("access-token"))
    uow.connections.connection = replace(active, access_token_secret_ref=reference)
    uow.provider_payloads.fail_creation = True
    rollbacks_before_persistence_failure = uow.rollback_count
    with pytest.raises(PersistenceConflictError):
        run(service.execute(sync_input(account)))
    assert not uow.content_items.items
    assert uow.rollback_count == rollbacks_before_persistence_failure + 1


def test_content_listing_application_has_no_instagram_import_or_type() -> None:
    application_directory = Path(__file__).parents[1] / "src" / "app" / "social" / "application"
    application_source = "\n".join(path.read_text() for path in application_directory.glob("*.py"))
    assert "instagram" not in application_source.lower()


def test_equal_legacy_subject_does_not_authorize_an_unlinked_account() -> None:
    account = social_account()
    connection = replace(
        active_connection(account),
        social_account_id=None,
        provider_subject_id=account.provider_account_id,
    )
    provider = FakeContentProvider(ContentPage(items=(), next_cursor=None))
    service = ListAndPersistSocialAccountContentPage(
        InMemoryTokenVault(), provider, FakeContentSyncUnitOfWork(account, connection)
    )
    with pytest.raises(ContentSyncError, match="active_connection_not_found"):
        run(service.execute(sync_input(account)))
    assert provider.calls == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_content_page_sync_persists_reel_against_postgres() -> None:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    creator_id = uuid4()
    account_id = uuid4()
    provider_account_id = f"integration-{uuid4()}"
    provider_content_id = f"reel-{uuid4()}"
    vault = InMemoryTokenVault()
    reference = await vault.store("access-token")
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Content sync integration creator"))
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=provider_account_id,
                raw_payload={"id": provider_account_id},
                fetched_at=NOW,
            )
        )
        session.add(
            SocialConnection(
                creator_id=creator_id,
                provider=SocialPlatform.INSTAGRAM,
                provider_subject_id=f"principal:{provider_account_id}",
                provider_issuer="test-app",
                social_account_id=account_id,
                status=SocialConnectionStatus.ACTIVE,
                granted_scopes=["instagram_business_basic"],
                access_token_secret_ref=reference,
            )
        )
        await session.commit()
    try:
        item = provider_item(
            provider_account_id=provider_account_id,
            provider_content_id=provider_content_id,
        )
        result = await ListAndPersistSocialAccountContentPage(
            vault,
            FakeContentProvider(ContentPage(items=(item,), next_cursor=None)),
            SqlAlchemyIngestionUnitOfWork(),
        ).execute(
            ListAndPersistSocialAccountContentPageInput(
                creator_id=creator_id, social_account_id=account_id
            )
        )
        async with SessionLocal() as session:
            payloads = list(
                (
                    await session.scalars(
                        select(ProviderPayload).where(
                            ProviderPayload.content_item_id == result.content_items[0].id
                        )
                    )
                ).all()
            )
        assert result.created_count == 1
        assert len(payloads) == 1
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.execute(
                delete(ProviderPayload).where(ProviderPayload.external_id == provider_content_id)
            )
            await session.commit()
        await engine.dispose()


def social_account() -> SocialAccountRecord:
    return SocialAccountRecord(
        id=UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f"),
        creator_id=UUID("a5e923f5-079e-4846-9f60-9cda84e30c51"),
        provider="instagram",
        provider_account_id="17841400000000000",
    )


def active_connection(account: SocialAccountRecord) -> ConnectionRecord:
    return ConnectionRecord(
        id=uuid4(),
        creator_id=account.creator_id,
        provider=account.provider,
        provider_subject_id="app-scoped-principal",
        provider_issuer="test-app",
        social_account_id=account.id,
        status="active",
        granted_scopes=("instagram_business_basic",),
        access_token_secret_ref=None,
        refresh_token_secret_ref=None,
    )


def provider_item(
    *,
    provider_account_id: str = "17841400000000000",
    provider_content_id: str = "reel-1",
    caption: str | None = "Original caption",
    payload: dict[str, object] | None = None,
    media_url: str | None = None,
) -> ProviderContentItem:
    return ProviderContentItem(
        provider="instagram",
        provider_account_id=provider_account_id,
        provider_content_id=provider_content_id,
        kind="short_video",
        caption=caption,
        permalink=f"https://www.instagram.com/reel/{provider_content_id}/",
        published_at=NOW,
        duration_seconds=Decimal("12.5"),
        raw_payload=payload or {"id": provider_content_id, "caption": caption},
        provider_api_version="v25.0",
        fetched_at=NOW,
        media_url=media_url,
    )


def sync_input(
    account: SocialAccountRecord, *, creator_id: UUID | None = None
) -> ListAndPersistSocialAccountContentPageInput:
    return ListAndPersistSocialAccountContentPageInput(
        creator_id=creator_id or account.creator_id,
        social_account_id=account.id,
        page_size=25,
    )


def run[T](awaitable: Coroutine[object, object, T]) -> T:
    return asyncio.run(awaitable)


def test_null_issuer_linked_connection_never_calls_content_provider() -> None:
    account, vault = social_account(), InMemoryTokenVault()
    reference = run(vault.store("credential"))
    legacy = replace(
        active_connection(account), provider_issuer=None, access_token_secret_ref=reference
    )
    uow = FakeContentSyncUnitOfWork(account, legacy)
    provider = FakeContentProvider(ContentPage(items=(), next_cursor=None))
    with pytest.raises(ContentSyncError, match="active_connection_not_found"):
        run(
            ListAndPersistSocialAccountContentPage(vault, provider, uow).execute(
                sync_input(account)
            )
        )
    assert not provider.calls
