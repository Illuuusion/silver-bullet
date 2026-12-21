"""Production exchange and identity verification, independent of creator content."""

import asyncio
from dataclasses import dataclass, field

from app.infrastructure.platforms.instagram.oauth import (
    INSTAGRAM_REELS_INSIGHTS_SCOPES,
    InstagramHttpClient,
    InstagramOAuthAdapterError,
    InstagramOAuthConfig,
    InstagramOAuthProvider,
    required_access_token,
    required_long_token_lifetime,
)


@dataclass(frozen=True)
class VerifiedCredential:
    access_token: str = field(repr=False)
    expires_in: int
    # Application contract capabilities; not a per-user permission exercise.
    contract_scopes: tuple[str, ...]


class InstagramCredentialUpgradeProvider(InstagramOAuthProvider):
    async def refresh(self, token: str, *, issuer: str) -> VerifiedCredential:
        if issuer != self._config.app_id:
            raise InstagramOAuthAdapterError("identity_mismatch")
        async with asyncio.timeout(45):
            response = await self._http_client.request_json(
                "GET",
                "https://graph.instagram.com/refresh_access_token",
                params={"grant_type": "ig_refresh_token", "access_token": token},
            )
            access_token = required_access_token(response)
            lifetime = required_long_token_lifetime(response)
            if response.get("token_type") != "bearer":
                raise InstagramOAuthAdapterError("malformed_response")
            return VerifiedCredential(access_token, lifetime, ())

    def __init__(
        self, config: InstagramOAuthConfig, http_client: InstagramHttpClient | None = None
    ) -> None:
        super().__init__(config, http_client)
        if self._config.graph_base_url.rstrip("/") != "https://graph.instagram.com":
            raise InstagramOAuthAdapterError("invalid_authorization_configuration")

    async def upgrade(
        self, token: str, *, subject: str, resource: str, issuer: str
    ) -> VerifiedCredential:
        if issuer != self._config.app_id:
            raise InstagramOAuthAdapterError("identity_mismatch")
        async with asyncio.timeout(45):
            response = await self._extend_access_token(token)
            new_token = required_access_token(response)
            lifetime = required_long_token_lifetime(response)
            if response.get("token_type") != "bearer":
                raise InstagramOAuthAdapterError("malformed_response")
            account = await self.discover_account(new_token)
            if (
                account.identity is None
                or account.identity.subject_id != subject
                or account.identity.issuer != issuer
            ):
                raise InstagramOAuthAdapterError("identity_mismatch")
            if account.provider_account_id != resource:
                raise InstagramOAuthAdapterError("resource_mismatch")
            return VerifiedCredential(new_token, lifetime, INSTAGRAM_REELS_INSIGHTS_SCOPES)
