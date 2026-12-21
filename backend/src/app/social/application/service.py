import json
from dataclasses import replace
from hashlib import sha256
from uuid import UUID

from app.social.application.dtos import (
    ContentItemRecord,
    MetricSnapshotRecord,
    NormalizedContentIngestion,
    PersistenceResult,
    ProviderPayloadInput,
    ProviderPayloadRecord,
    SocialAccountRecord,
)
from app.social.application.ports import IngestionUnitOfWork


class PersistNormalizedContent:
    """Persist already-normalized provider data without knowing platform SDK details."""

    def __init__(self, unit_of_work: IngestionUnitOfWork) -> None:
        self._unit_of_work = unit_of_work

    async def execute(self, data: NormalizedContentIngestion) -> PersistenceResult:
        async with self._unit_of_work:
            account = await self._upsert_social_account(data)
            account_payload = await self._persist_payload(
                data.account_payload, social_account_id=account.id, content_item_id=None
            )

            content = await self._upsert_content_item(data, account.id)
            content_payload = await self._persist_payload(
                data.content_payload, social_account_id=account.id, content_item_id=content.id
            )

            snapshots: list[MetricSnapshotRecord] = []
            for snapshot in data.metric_snapshots:
                payload = await self._persist_payload(
                    snapshot.provider_payload,
                    social_account_id=account.id,
                    content_item_id=content.id,
                )
                existing = await self._unit_of_work.metric_snapshots.find_by_observation(
                    content.id, snapshot.metric_name, snapshot.observed_at
                )
                if existing is None:
                    existing = await self._unit_of_work.metric_snapshots.create(
                        content.id, payload.id, snapshot
                    )
                snapshots.append(existing)

            await self._unit_of_work.commit()

        return PersistenceResult(
            social_account=account,
            content_item=content,
            account_payload=account_payload,
            content_payload=content_payload,
            metric_snapshots=tuple(snapshots),
        )

    async def _upsert_social_account(self, data: NormalizedContentIngestion) -> SocialAccountRecord:
        account = await self._unit_of_work.social_accounts.find_by_provider_identity(
            data.social_account.provider, data.social_account.provider_account_id
        )
        if account is None:
            return await self._unit_of_work.social_accounts.create(data.social_account)
        return await self._unit_of_work.social_accounts.update(account.id, data.social_account)

    async def _upsert_content_item(
        self, data: NormalizedContentIngestion, social_account_id: UUID
    ) -> ContentItemRecord:
        content = await self._unit_of_work.content_items.find_by_provider_identity(
            social_account_id, data.content_item.provider_content_id
        )
        if content is None:
            return await self._unit_of_work.content_items.create(
                social_account_id, data.social_account.provider, data.content_item
            )
        return await self._unit_of_work.content_items.update(content.id, data.content_item)

    async def _persist_payload(
        self,
        data: ProviderPayloadInput,
        *,
        social_account_id: UUID | None,
        content_item_id: UUID | None,
    ) -> ProviderPayloadRecord:
        immutable_data = self._with_payload_hash(data)
        existing = await self._unit_of_work.provider_payloads.find_by_identity(immutable_data)
        if existing is not None:
            return existing
        return await self._unit_of_work.provider_payloads.create(
            immutable_data, social_account_id, content_item_id
        )

    @staticmethod
    def _with_payload_hash(data: ProviderPayloadInput) -> ProviderPayloadInput:
        if data.payload_sha256 is not None:
            return data
        encoded_payload = json.dumps(data.payload, sort_keys=True, separators=(",", ":"))
        return replace(data, payload_sha256=sha256(encoded_payload.encode()).hexdigest())
