"""Anonymous browser authorization using the shared single-use OAuth state port."""

import hmac
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

from app.identity.contracts import IdentityConflict, IssuedSession
from app.identity.security import digest, new_secret, valid_secret
from app.social.application.account_discovery_dtos import DiscoveredProviderAccount
from app.social.application.account_discovery_ports import SocialAccountDiscoveryProvider
from app.social.application.connection_dtos import (
    AuthorizationRequest,
    AuthorizationResult,
    OAuthState,
    StartedSocialConnection,
)
from app.social.application.connection_ports import OAuthProvider, OAuthStateStore
from app.social.application.errors import OAuthProviderError, OAuthStateError


@dataclass(frozen=True)
class InstagramIssuedSession(IssuedSession):
    connection_state: str = "requires_credential_upgrade"
    legal_required: bool = False


class InstagramSignupNotEnabled(Exception):
    """Unknown identity cannot create an owner under the current signup policy."""


@dataclass(frozen=True, repr=False)
class VerifiedInstagramAuthorization:
    """Transient server proof; never serialize tokens or accept this from a browser."""

    result: AuthorizationResult
    account: DiscoveredProviderAccount
    verified_at: datetime


@dataclass(frozen=True, repr=False)
class InstagramRecoveryTarget:
    """Private read-only snapshot of an existing owned account/connection join."""

    user_id: UUID
    creator_id: UUID
    social_account_id: UUID
    issuer: str | None
    subject: str | None
    identifier_namespace: str
    resource_id: str


def prepare_owner_recovery(
    proof: VerifiedInstagramAuthorization, target: InstagramRecoveryTarget, *, now: datetime
) -> InstagramRecoveryTarget:
    """Compare stable OAuth anchors only. This grants no session or write permission.

    Binding requires a separate owner-approved transaction that rechecks ownership
    and uniqueness. Never use username, token-response user_id or resource as subject.
    """
    result, account = proof.result, proof.account
    if (
        not timedelta(0) <= now - proof.verified_at <= timedelta(minutes=10)
        or account.provider != "instagram"
        or account.identity != result.identity
        or not target.issuer
        or not target.subject
        or result.identity.issuer != target.issuer
        or result.identity.subject_id != target.subject
        or target.identifier_namespace != "instagram-graph-user"
        or account.identifier_namespace != target.identifier_namespace
        or not target.resource_id
        or result.provider_account_id != target.resource_id
        or account.provider_account_id != target.resource_id
    ):
        raise IdentityConflict
    return target


class InstagramLoginPersistence(Protocol):
    async def complete(
        self,
        result: AuthorizationResult,
        account: DiscoveredProviderAccount,
        *,
        signup_enabled: bool,
        previous_session: str,
    ) -> InstagramIssuedSession: ...


class InstagramAuthentication:
    def __init__(
        self,
        provider: OAuthProvider,
        discovery: SocialAccountDiscoveryProvider,
        states: OAuthStateStore,
        persistence: InstagramLoginPersistence,
        *,
        issuer: str,
        redirect_uri: str,
        scopes: tuple[str, ...],
        ttl_seconds: int,
        login_enabled: bool,
        signup_enabled: bool,
    ) -> None:
        self.provider, self.discovery, self.states = provider, discovery, states
        self.persistence = persistence
        self.issuer, self.redirect_uri, self.scopes = issuer, redirect_uri, scopes
        self.ttl_seconds = ttl_seconds
        self.login_enabled, self.signup_enabled = login_enabled, signup_enabled

    async def start(self, binding: str) -> StartedSocialConnection:
        if not valid_secret(binding):
            raise OAuthStateError("Browser binding unavailable")
        # No Creator exists for anonymous login. The sentinel is never used for ownership.
        state = OAuthState(
            value=new_secret(),
            provider="instagram",
            creator_id=UUID(int=0),
            redirect_uri=self.redirect_uri,
            expires_at=datetime.now(UTC) + timedelta(seconds=self.ttl_seconds),
            purpose="instagram_login",
            browser_binding_digest=digest("instagram-binding", binding),
        )
        await self.states.create(state)
        url = await self.provider.build_authorization_request(
            AuthorizationRequest(
                state=state.value,
                redirect_uri=state.redirect_uri,
                scopes=self.scopes,
            )
        )
        return StartedSocialConnection(
            authorization_url=url.url,
            state=state.value,
            expires_at=state.expires_at,
        )

    async def complete(
        self, state: str, code: str, binding: str, previous_session: str
    ) -> InstagramIssuedSession:
        proof = await self.verify(state, code, binding)
        if not self.login_enabled:
            raise InstagramSignupNotEnabled
        return await self.persistence.complete(
            proof.result,
            proof.account,
            signup_enabled=self.signup_enabled,
            previous_session=previous_session,
        )

    async def verify(
        self, state: str, code: str, binding: str
    ) -> VerifiedInstagramAuthorization:
        """Verify fresh OAuth without creating users, identities, credentials or sessions.

        No public recovery endpoint is registered. Calling the real provider still
        requires explicit owner authorization; this method is not a login bypass.
        """
        authorization = await self.states.consume(state, now=datetime.now(UTC))
        if (
            authorization is None
            or authorization.provider != "instagram"
            or authorization.purpose != "instagram_login"
            or authorization.redirect_uri != self.redirect_uri
            or authorization.creator_id != UUID(int=0)
            or authorization.user_id is not None
            or authorization.session_id is not None
            or not valid_secret(binding)
            or authorization.browser_binding_digest is None
            or not hmac.compare_digest(
                authorization.browser_binding_digest, digest("instagram-binding", binding)
            )
        ):
            raise OAuthStateError("Authorization unavailable")
        result = await self.provider.exchange_code(code, self.redirect_uri)
        if self.scopes[0] not in result.tokens.granted_scopes:
            raise OAuthProviderError("missing_profile_permission")
        account = await self.discovery.discover_account(result.tokens.access_token)
        if (
            result.identity.issuer != self.issuer
            or not result.identity.subject_id.strip()
            or len(result.identity.subject_id) > 255
            or account.provider != "instagram"
            or account.identity != result.identity
            or account.provider_account_id != result.provider_account_id
            or not account.provider_account_id.strip()
        ):
            raise OAuthProviderError("identity_mismatch")
        return VerifiedInstagramAuthorization(result, account, datetime.now(UTC))
