"""Provider-neutral discovery and canonical persistence of a connected social account."""

import json
from dataclasses import replace
from hashlib import sha256
from uuid import UUID

from app.social.application.account_discovery_dtos import (
    DiscoveredProviderAccount,
    DiscoveredSocialAccountResult,
)
from app.social.application.account_discovery_ports import (
    SocialAccountDiscoveryProvider,
    SocialAccountDiscoveryUnitOfWork,
)
from app.social.application.connection_dtos import ConnectionRecord
from app.social.application.connection_eligibility import (
    has_usable_authorization,
    nonblank_identifier,
)
from app.social.application.connection_ports import TokenVault
from app.social.application.dtos import (
    NormalizedSocialAccount,
    ProviderPayloadInput,
    ProviderPayloadRecord,
    SocialAccountRecord,
)
from app.social.application.errors import AccountDiscoveryError


class DiscoverConnectedSocialAccount:
    """Fetch and idempotently persist account metadata for an active connection."""

    def __init__(
        self,
        token_vault: TokenVault,
        account_provider: SocialAccountDiscoveryProvider,
        unit_of_work: SocialAccountDiscoveryUnitOfWork,
    ) -> None:
        self._token_vault = token_vault
        self._account_provider = account_provider
        self._unit_of_work = unit_of_work

    async def execute(self, connection: ConnectionRecord) -> DiscoveredSocialAccountResult:
        if connection.access_token_secret_ref is None:
            raise AccountDiscoveryError("missing_access_token")
        if not has_usable_authorization(connection):
            raise AccountDiscoveryError("access_token_unavailable")
        access_token = await self._token_vault.retrieve(connection.access_token_secret_ref)
        if access_token is None:
            raise AccountDiscoveryError("access_token_unavailable")
        if connection.provider != self._account_provider.provider:
            raise AccountDiscoveryError("provider_mismatch")

        discovered = await self._account_provider.discover_account(access_token)
        if discovered.provider != connection.provider:
            raise AccountDiscoveryError("provider_mismatch")
        if (
            discovered.identity is None
            or not nonblank_identifier(discovered.provider_account_id)
            or discovered.identity.subject_id != connection.provider_subject_id
            or discovered.identity.issuer != connection.provider_issuer
        ):
            raise AccountDiscoveryError("identity_mismatch")
        normalized = NormalizedSocialAccount(
            creator_id=connection.creator_id,
            provider=discovered.provider,
            provider_account_id=discovered.provider_account_id,
            identifier_namespace=discovered.identifier_namespace,
            handle=discovered.handle,
            display_name=discovered.display_name,
            raw_payload=discovered.raw_payload,
            provider_api_version=discovered.provider_api_version,
            fetched_at=discovered.fetched_at,
            account_type=discovered.account_type,
        )
        payload_input = _payload_input(discovered)
        async with self._unit_of_work:
            account = await self._upsert_account(normalized)
            await self._unit_of_work.connections.link_account(connection, account.id)
            payload = await self._persist_payload(payload_input, account.id)
            await self._unit_of_work.commit()
        return DiscoveredSocialAccountResult(
            social_account=account,
            provider=discovered.provider,
            handle=discovered.handle,
            provider_payload_id=payload.id,
        )

    async def _upsert_account(self, data: NormalizedSocialAccount) -> SocialAccountRecord:
        account = await self._unit_of_work.social_accounts.find_by_provider_identity(
            data.provider, data.provider_account_id
        )
        if account is None:
            return await self._unit_of_work.social_accounts.create(data)
        if account.creator_id != data.creator_id:
            raise AccountDiscoveryError("account_unavailable")
        return await self._unit_of_work.social_accounts.update(account.id, data)

    async def _persist_payload(
        self, data: ProviderPayloadInput, social_account_id: UUID
    ) -> ProviderPayloadRecord:
        existing = await self._unit_of_work.provider_payloads.find_by_identity(data)
        if existing is not None:
            return existing
        return await self._unit_of_work.provider_payloads.create(data, social_account_id, None)


def _payload_input(discovered: DiscoveredProviderAccount) -> ProviderPayloadInput:
    payload = ProviderPayloadInput(
        provider=discovered.provider,
        resource_type="account",
        external_id=discovered.provider_account_id,
        payload=discovered.raw_payload,
        provider_api_version=discovered.provider_api_version,
        fetched_at=discovered.fetched_at,
    )
    encoded_payload = json.dumps(payload.payload, sort_keys=True, separators=(",", ":"))
    return replace(payload, payload_sha256=sha256(encoded_payload.encode()).hexdigest())
