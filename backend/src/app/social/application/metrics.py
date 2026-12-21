"""Provider-neutral synchronization of append-only content metric observations."""

import json
from dataclasses import replace
from hashlib import sha256

from app.social.application.connection_eligibility import is_verified_connection
from app.social.application.connection_ports import TokenVault
from app.social.application.dtos import (
    MetricSnapshotRecord,
    NormalizedMetricSnapshot,
    ProviderPayloadInput,
)
from app.social.application.errors import ContentSyncError
from app.social.application.metrics_dtos import SyncContentMetricsInput, SyncContentMetricsResult
from app.social.application.metrics_ports import ContentMetricsProvider, MetricsSyncUnitOfWork


class SyncContentMetrics:
    def __init__(
        self,
        token_vault: TokenVault,
        provider: ContentMetricsProvider,
        unit_of_work: MetricsSyncUnitOfWork,
    ) -> None:
        self._token_vault = token_vault
        self._provider = provider
        self._unit_of_work = unit_of_work

    async def execute(self, data: SyncContentMetricsInput) -> SyncContentMetricsResult:
        async with self._unit_of_work:
            content, account, connection = await self._context(data)
        if connection.access_token_secret_ref is None:
            raise ContentSyncError("missing_access_token")
        token = await self._token_vault.retrieve(connection.access_token_secret_ref)
        if token is None:
            raise ContentSyncError("access_token_unavailable")
        result = await self._provider.get_content_metrics(token, content.provider_content_id)
        for observation in result.observations:
            if (
                not observation.metric_value.is_finite()
                or not 0 <= observation.metric_value < 100_000_000_000_000
                or observation.observed_at.tzinfo is None
                or result.fetched_at.tzinfo is None
                or observation.observed_at > result.fetched_at
            ):
                raise ContentSyncError("invalid_metric_observation")
        snapshots: list[MetricSnapshotRecord] = []
        async with self._unit_of_work:
            await self._unit_of_work.lock_account(data.creator_id, account.id)
            content, account, current = await self._context(data)
            if (
                current.id != connection.id
                or current.authorization_generation != connection.authorization_generation
                or current.access_token_secret_ref != connection.access_token_secret_ref
            ):
                raise ContentSyncError("authorization_superseded")
            payload_input = ProviderPayloadInput(
                provider=account.provider,
                resource_type="metrics",
                external_id=content.provider_content_id,
                payload=result.raw_payload,
                provider_api_version=result.provider_api_version,
                fetched_at=result.fetched_at,
            )
            encoded = json.dumps(payload_input.payload, sort_keys=True, separators=(",", ":"))
            payload_input = replace(
                payload_input, payload_sha256=sha256(encoded.encode()).hexdigest()
            )
            payload = await self._unit_of_work.provider_payloads.find_by_identity(payload_input)
            if payload is None:
                payload = await self._unit_of_work.provider_payloads.create(
                    payload_input, account.id, content.id
                )
            for observation in result.observations:
                existing = await self._unit_of_work.metric_snapshots.find_by_observation(
                    content.id, observation.metric_name, observation.observed_at
                )
                if existing is None:
                    existing = await self._unit_of_work.metric_snapshots.create(
                        content.id,
                        payload.id,
                        NormalizedMetricSnapshot(
                            metric_name=observation.metric_name,
                            metric_value=observation.metric_value,
                            observed_at=observation.observed_at,
                            fetched_at=result.fetched_at,
                            provider_payload=payload_input,
                        ),
                    )
                snapshots.append(existing)
            await self._unit_of_work.commit()
        return SyncContentMetricsResult(
            content_item_id=content.id, observed_at=result.fetched_at, metrics=tuple(snapshots)
        )

    async def _context(self, data: SyncContentMetricsInput):
        content = await self._unit_of_work.content_items.find_by_id(data.content_item_id)
        if content is None:
            raise ContentSyncError("content_item_not_found")
        account = await self._unit_of_work.social_accounts.find_by_id(content.social_account_id)
        if account is None or account.creator_id != data.creator_id:
            raise ContentSyncError("content_item_not_owned")
        if account.provider != self._provider.provider:
            raise ContentSyncError("provider_mismatch")
        connection = await self._unit_of_work.connections.find_active_by_social_account(
            data.creator_id, account.provider, account.id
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
        return content, account, connection
