"""Session-bound, explicit browser authorization. No content synchronization."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import Protocol
from uuid import UUID

from app.social.application.account_discovery_dtos import DiscoveredProviderAccount
from app.social.application.account_discovery_ports import SocialAccountDiscoveryProvider
from app.social.application.connection_dtos import (
    AuthorizationResult,
    StartedSocialConnection,
    StartSocialConnectionInput,
)
from app.social.application.connection_eligibility import nonblank_identifier
from app.social.application.connection_ports import OAuthProvider, OAuthStateStore
from app.social.application.connections import StartSocialConnection
from app.social.application.errors import OAuthProviderError, OAuthStateError


@dataclass(frozen=True, kw_only=True)
class ConnectionActor:
    user_id: UUID
    session_id: UUID
    creator_id: UUID
    social_account_id: UUID | None = None
    adding_account: bool = False


@dataclass(frozen=True, kw_only=True)
class BrowserConnectionStatus:
    provider: str
    state: str = "not_connected"
    connection_id: UUID | None = None
    social_account_id: UUID | None = None
    username: str | None = None
    display_name: str | None = None
    profile_access: bool = False
    insights_access: bool = False
    reconnect_required: bool = False
    token_expires_at: datetime | None = None
    connected_at: datetime | None = None
    last_authorized_at: datetime | None = None
    authorization_generation: int = 0


class BrowserConnectionPersistence(Protocol):
    async def status(self, actor: ConnectionActor, provider: str) -> BrowserConnectionStatus: ...

    async def authorize(
        self,
        actor: ConnectionActor,
        provider: str,
        result: AuthorizationResult,
        account: DiscoveredProviderAccount,
        *,
        expected_connection_id: UUID | None,
        expected_generation: int,
        basic_scope: str,
        insights_scope: str,
        operation_hash: str | None = None,
    ) -> BrowserConnectionStatus: ...

    async def disconnect(
        self, actor: ConnectionActor, provider: str, connection_id: UUID
    ) -> BrowserConnectionStatus: ...


class BrowserSocialConnections:
    def __init__(
        self,
        start: StartSocialConnection,
        provider: OAuthProvider,
        discovery: SocialAccountDiscoveryProvider,
        states: OAuthStateStore,
        persistence: BrowserConnectionPersistence,
        *,
        redirect_uri: str,
        basic_scope: str,
        insights_scope: str,
    ) -> None:
        self._start, self._provider, self._discovery = start, provider, discovery
        self._states, self._persistence = states, persistence
        self._redirect_uri = redirect_uri
        self._basic_scope, self._insights_scope = basic_scope, insights_scope

    async def start(
        self, actor: ConnectionActor, *, add_new: bool = False
    ) -> StartedSocialConnection:
        current = (
            BrowserConnectionStatus(provider=self._provider.provider)
            if add_new
            else await self.status(actor)
        )
        return await self._start.execute(
            StartSocialConnectionInput(
                creator_id=actor.creator_id,
                user_id=actor.user_id,
                session_id=actor.session_id,
                provider=self._provider.provider,
                redirect_uri=self._redirect_uri,
                scopes=(self._basic_scope, self._insights_scope),
                purpose="add" if add_new else "reconnect" if current.connection_id else "connect",
                connection_id=current.connection_id,
                authorization_generation=current.authorization_generation,
            )
        )

    async def complete(
        self, actor: ConnectionActor, *, state: str, code: str
    ) -> BrowserConnectionStatus:
        authorization = await self._states.consume(state, now=datetime.now(UTC))
        if (
            authorization is None
            or authorization.provider != self._provider.provider
            or authorization.user_id != actor.user_id
            or authorization.session_id != actor.session_id
            or authorization.creator_id != actor.creator_id
            or authorization.redirect_uri != self._redirect_uri
            or authorization.purpose not in {"connect", "reconnect", "add"}
            or (authorization.purpose == "reconnect") != (authorization.connection_id is not None)
        ):
            raise OAuthStateError("Authorization is unavailable")
        result = await self._provider.exchange_code(code, self._redirect_uri)
        if self._basic_scope not in result.tokens.granted_scopes:
            raise OAuthProviderError("missing_profile_permission")
        account = await self._discovery.discover_account(result.tokens.access_token)
        if (
            account.provider != self._provider.provider
            or not nonblank_identifier(result.identity.issuer)
            or not nonblank_identifier(result.identity.subject_id)
            or account.identity != result.identity
            or account.provider_account_id != result.provider_account_id
            or not nonblank_identifier(account.provider_account_id)
            or not nonblank_identifier(account.identifier_namespace)
        ):
            raise OAuthProviderError("identity_mismatch")
        return await self._persistence.authorize(
            replace(actor, adding_account=authorization.purpose == "add"),
            self._provider.provider,
            result,
            account,
            expected_connection_id=authorization.connection_id,
            expected_generation=authorization.authorization_generation,
            basic_scope=self._basic_scope,
            insights_scope=self._insights_scope,
            operation_hash=sha256(state.encode()).hexdigest(),
        )

    async def status(self, actor: ConnectionActor) -> BrowserConnectionStatus:
        return await self._persistence.status(actor, self._provider.provider)

    async def disconnect(
        self, actor: ConnectionActor, connection_id: UUID
    ) -> BrowserConnectionStatus:
        # Local credential retirement; no claim of provider-side revocation.
        return await self._persistence.disconnect(actor, self._provider.provider, connection_id)
