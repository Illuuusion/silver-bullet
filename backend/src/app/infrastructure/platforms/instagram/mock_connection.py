"""Explicit development consent simulator. Never used by production or sync."""

from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from urllib.parse import urlencode

from app.infrastructure.platforms.instagram.oauth import (
    INSTAGRAM_REELS_INSIGHTS_SCOPES,
    InstagramAuthorizationUrl,
)
from app.social.application.account_discovery_dtos import DiscoveredProviderAccount
from app.social.application.connection_dtos import (
    AuthorizationRequest,
    AuthorizationResult,
    ProviderIdentity,
    TokenSet,
)
from app.social.application.errors import OAuthProviderError


class MockInstagramConnectionProvider:
    provider = "instagram"

    def __init__(self, origin: str, account_id: str) -> None:
        self._origin, self._account_id = origin, account_id
        self._requests: dict[str, str] = {}
        self._codes: dict[str, str] = {}

    async def build_authorization_request(
        self, request: AuthorizationRequest
    ) -> InstagramAuthorizationUrl:
        # Process-only mock coordination; real authorization state remains in Redis.
        if len(self._requests) >= 100:
            self._requests.clear()
        self._requests[request.state] = request.redirect_uri
        return InstagramAuthorizationUrl(
            url=f"{self._origin}/connect/instagram/mock?{urlencode({'state': request.state})}"
        )

    def consent(self, state: str) -> str:
        redirect = self._requests.pop(state, None)
        if redirect is None:
            raise OAuthProviderError("invalid_authorization_code")
        code = token_urlsafe(32)
        if len(self._codes) >= 100:
            self._codes.clear()
        self._codes[code] = redirect
        return f"{redirect}?{urlencode({'code': code, 'state': state})}"

    async def exchange_code(
        self, authorization_code: str, redirect_uri: str
    ) -> AuthorizationResult:
        if self._codes.pop(authorization_code, None) != redirect_uri:
            raise OAuthProviderError("invalid_authorization_code")
        return AuthorizationResult(
            identity=ProviderIdentity(
                subject_id=f"mock-principal-{self._account_id}", issuer="mock-instagram-app"
            ),
            provider_account_id=self._account_id,
            tokens=TokenSet(
                access_token="mock-provider-credential",
                refresh_token=None,
                granted_scopes=INSTAGRAM_REELS_INSIGHTS_SCOPES,
                access_token_expires_at=datetime.now(UTC) + timedelta(days=60),
                refresh_token_expires_at=None,
            ),
        )

    async def discover_account(self, access_token: str) -> DiscoveredProviderAccount:
        if access_token != "mock-provider-credential":
            raise OAuthProviderError("authentication_or_permission_failure")
        return DiscoveredProviderAccount(
            provider=self.provider,
            identifier_namespace="instagram-graph-user",
            provider_account_id=self._account_id,
            identity=ProviderIdentity(
                subject_id=f"mock-principal-{self._account_id}", issuer="mock-instagram-app"
            ),
            handle="silver_bullet_test",
            display_name="Silver Bullet test account",
            account_type="CREATOR",
            raw_payload={"id": f"principal:{self._account_id}", "user_id": self._account_id},
            provider_api_version="mock",
            fetched_at=datetime.now(UTC),
        )

    async def refresh_token(self, refresh_token: str) -> AuthorizationResult:
        raise OAuthProviderError("unsupported_operation")

    async def revoke(self, access_token: str) -> None:
        del access_token
