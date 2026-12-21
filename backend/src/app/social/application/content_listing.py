"""Provider-neutral, bounded content listing and canonical persistence."""

import json
from dataclasses import replace
from hashlib import sha256
from uuid import UUID

from app.social.application.connection_dtos import ConnectionRecord
from app.social.application.connection_eligibility import is_verified_connection
from app.social.application.connection_ports import TokenVault
from app.social.application.content_listing_dtos import (
    ContentPagePersistenceResult,
    ListAndPersistSocialAccountContentPageInput,
    ProviderContentItem,
)
from app.social.application.content_listing_ports import (
    ContentListingProvider,
    ContentSyncUnitOfWork,
)
from app.social.application.dtos import (
    ContentItemRecord,
    NormalizedContentItem,
    ProviderPayloadInput,
    ProviderPayloadRecord,
    SocialAccountRecord,
)
from app.social.application.errors import ContentSyncError


class ListAndPersistSocialAccountContentPage:
    """List one provider page and persist only canonical items emitted by that provider."""

    def __init__(
        self,
        token_vault: TokenVault,
        content_provider: ContentListingProvider,
        unit_of_work: ContentSyncUnitOfWork,
    ) -> None:
        self._token_vault = token_vault
        self._content_provider = content_provider
        self._unit_of_work = unit_of_work

    async def execute(
        self, data: ListAndPersistSocialAccountContentPageInput
    ) -> ContentPagePersistenceResult:
        account, connection = await self._load_context(data)
        if connection.access_token_secret_ref is None:
            raise ContentSyncError("missing_access_token")
        access_token = await self._token_vault.retrieve(connection.access_token_secret_ref)
        if access_token is None:
            raise ContentSyncError("access_token_unavailable")

        page = await self._content_provider.list_content_page(
            access_token,
            account.provider_account_id,
            cursor=data.cursor,
            page_size=data.page_size,
        )

        created_count = 0
        updated_count = 0
        persisted: list[ContentItemRecord] = []
        media_references: list[tuple[UUID, str]] = []
        async with self._unit_of_work:
            # Revalidate ownership and active connection after the external call.
            account, _ = await self._validated_context(data)
            for item in page.items:
                if (
                    item.provider != account.provider
                    or item.provider_account_id != account.provider_account_id
                ):
                    raise ContentSyncError("provider_account_mismatch")
                record, created = await self.upsert_item(account, item)
                await self.persist_payload(account.id, record.id, item)
                if item.media_url is not None:
                    media_references.append((record.id, item.media_url))
                persisted.append(record)
                if created:
                    created_count += 1
                else:
                    updated_count += 1
            await self._unit_of_work.content_media_references.acquire_reference_slots(
                (content_item_id, "video") for content_item_id, _ in media_references
            )
            for content_item_id, source_url in media_references:
                await self._unit_of_work.content_media_references.upsert_reference(
                    content_item_id, "video", source_url, slot_lock_held=True
                )
            await self._unit_of_work.commit()

        return ContentPagePersistenceResult(
            content_items=tuple(persisted),
            next_cursor=page.next_cursor,
            created_count=created_count,
            updated_count=updated_count,
        )

    async def _load_context(
        self, data: ListAndPersistSocialAccountContentPageInput
    ) -> tuple[SocialAccountRecord, ConnectionRecord]:
        async with self._unit_of_work:
            return await self._validated_context(data)

    async def _validated_context(
        self, data: ListAndPersistSocialAccountContentPageInput
    ) -> tuple[SocialAccountRecord, ConnectionRecord]:
        account = await self._unit_of_work.social_accounts.find_by_id(data.social_account_id)
        if account is None:
            raise ContentSyncError("social_account_not_found")
        if account.creator_id != data.creator_id:
            raise ContentSyncError("social_account_not_owned")
        if account.provider != self._content_provider.provider:
            raise ContentSyncError("provider_mismatch")
        connection = await self._unit_of_work.connections.find_active_by_social_account(
            account.creator_id, account.provider, account.id
        )
        if connection is None:
            raise ContentSyncError("active_connection_not_found")
        if connection.access_token_secret_ref is None:
            raise ContentSyncError("missing_access_token")
        if not is_verified_connection(
            connection,
            account_relation_valid=(
                connection.social_account_id == account.id
                and connection.creator_id == account.creator_id
                and connection.provider == account.provider
            ),
        ):
            raise ContentSyncError("active_connection_not_found")
        return account, connection

    async def upsert_item(
        self, account: SocialAccountRecord, item: ProviderContentItem
    ) -> tuple[ContentItemRecord, bool]:
        normalized = NormalizedContentItem(
            provider_content_id=item.provider_content_id,
            kind=item.kind,
            caption=item.caption,
            permalink=item.permalink,
            published_at=item.published_at,
            duration_seconds=item.duration_seconds,
            raw_payload=item.raw_payload,
            provider_api_version=item.provider_api_version,
            fetched_at=item.fetched_at,
        )
        existing = await self._unit_of_work.content_items.find_by_provider_identity(
            account.id, item.provider_content_id
        )
        if existing is None:
            return (
                await self._unit_of_work.content_items.create(
                    account.id, account.provider, normalized
                ),
                True,
            )
        return await self._unit_of_work.content_items.update(existing.id, normalized), False

    async def persist_payload(
        self, social_account_id: UUID, content_item_id: UUID, item: ProviderContentItem
    ) -> ProviderPayloadRecord:
        data = ProviderPayloadInput(
            provider=item.provider,
            resource_type="content",
            external_id=item.provider_content_id,
            payload=item.raw_payload,
            provider_api_version=item.provider_api_version,
            fetched_at=item.fetched_at,
        )
        encoded = json.dumps(data.payload, sort_keys=True, separators=(",", ":"))
        immutable = replace(data, payload_sha256=sha256(encoded.encode()).hexdigest())
        existing = await self._unit_of_work.provider_payloads.find_by_identity(immutable)
        if existing is not None:
            return existing
        return await self._unit_of_work.provider_payloads.create(
            immutable, social_account_id, content_item_id
        )
