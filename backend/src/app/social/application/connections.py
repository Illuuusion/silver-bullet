"""Provider-neutral social connection lifecycle use cases."""

from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe

from app.social.application.connection_dtos import (
    AuthorizationRequest,
    CompleteSocialConnectionInput,
    ConnectionRecord,
    DisconnectSocialConnectionInput,
    OAuthState,
    StartedSocialConnection,
    StartSocialConnectionInput,
)
from app.social.application.connection_eligibility import (
    has_verified_principal,
    is_verified_connection,
    nonblank_identifier,
)
from app.social.application.connection_ports import (
    ConnectionUnitOfWork,
    OAuthProvider,
    OAuthStateStore,
    TokenVault,
)
from app.social.application.errors import OAuthStateError


class StartSocialConnection:
    def __init__(
        self, oauth_provider: OAuthProvider, state_store: OAuthStateStore, *, state_ttl: timedelta
    ) -> None:
        self._oauth_provider = oauth_provider
        self._state_store = state_store
        self._state_ttl = state_ttl

    async def execute(self, data: StartSocialConnectionInput) -> StartedSocialConnection:
        if data.provider != self._oauth_provider.provider:
            raise ValueError("OAuth provider does not match the requested provider")
        now = datetime.now(UTC)
        state = OAuthState(
            value=token_urlsafe(32),
            provider=data.provider,
            creator_id=data.creator_id,
            redirect_uri=data.redirect_uri,
            expires_at=now + self._state_ttl,
            user_id=data.user_id,
            session_id=data.session_id,
            purpose=data.purpose,
            connection_id=data.connection_id,
            authorization_generation=data.authorization_generation,
        )
        await self._state_store.create(state)
        authorization = await self._oauth_provider.build_authorization_request(
            AuthorizationRequest(
                state=state.value,
                redirect_uri=data.redirect_uri,
                scopes=data.scopes,
            )
        )
        return StartedSocialConnection(
            authorization_url=authorization.url, state=state.value, expires_at=state.expires_at
        )


class CompleteSocialConnection:
    def __init__(
        self,
        oauth_provider: OAuthProvider,
        state_store: OAuthStateStore,
        token_vault: TokenVault,
        unit_of_work: ConnectionUnitOfWork,
    ) -> None:
        self._oauth_provider = oauth_provider
        self._state_store = state_store
        self._token_vault = token_vault
        self._unit_of_work = unit_of_work

    async def execute(self, data: CompleteSocialConnectionInput) -> ConnectionRecord:
        state = await self._state_store.consume(data.state, now=datetime.now(UTC))
        if state is None or state.provider != data.provider or state.purpose != "legacy":
            raise OAuthStateError("OAuth state is invalid, expired, or already consumed")
        if data.provider != self._oauth_provider.provider:
            raise ValueError("OAuth provider does not match the authorization state")

        result = await self._oauth_provider.exchange_code(
            data.authorization_code, state.redirect_uri
        )
        if (
            not nonblank_identifier(result.identity.issuer)
            or not nonblank_identifier(result.identity.subject_id)
            or not nonblank_identifier(result.provider_account_id)
        ):
            raise OAuthStateError("Social connection is unavailable")
        access_ref: str | None = None
        refresh_ref: str | None = None
        try:
            async with self._unit_of_work:
                existing = (
                    await self._unit_of_work.connections.find_by_id(state.connection_id)
                    if state.connection_id is not None
                    else await self._unit_of_work.connections.find_by_provider_subject(
                        data.provider, result.identity.subject_id, result.identity.issuer
                    )
                )
                if state.connection_id is not None and existing is None:
                    raise OAuthStateError("Social connection is unavailable")
                if existing is not None and (
                    existing.creator_id != state.creator_id
                    or existing.provider != data.provider
                    or existing.provider_issuer != result.identity.issuer
                    or existing.provider_subject_id != result.identity.subject_id
                    or not has_verified_principal(existing)
                    or await self._unit_of_work.connections.linked_account_identity(existing)
                    != result.provider_account_id
                ):
                    # Unlinked legacy authorization must use verified browser completion.
                    raise OAuthStateError("Social connection is unavailable")
                access_ref = await self._token_vault.store(result.tokens.access_token)
                if result.tokens.refresh_token is not None:
                    refresh_ref = await self._token_vault.store(result.tokens.refresh_token)
                if existing is None:
                    connection = await self._unit_of_work.connections.create_active(
                        creator_id=state.creator_id,
                        provider=data.provider,
                        provider_subject_id=result.identity.subject_id,
                        provider_issuer=result.identity.issuer,
                        granted_scopes=result.tokens.granted_scopes,
                        access_token_secret_ref=access_ref,
                        refresh_token_secret_ref=refresh_ref,
                        access_token_expires_at=result.tokens.access_token_expires_at,
                        refresh_token_expires_at=result.tokens.refresh_token_expires_at,
                    )
                else:
                    connection = await self._unit_of_work.connections.activate(
                        existing.id,
                        granted_scopes=result.tokens.granted_scopes,
                        access_token_secret_ref=access_ref,
                        refresh_token_secret_ref=refresh_ref,
                        access_token_expires_at=result.tokens.access_token_expires_at,
                        refresh_token_expires_at=result.tokens.refresh_token_expires_at,
                    )
                await self._unit_of_work.commit()
        except BaseException:
            if access_ref is not None:
                await self._token_vault.delete(access_ref)
            if refresh_ref is not None:
                await self._token_vault.delete(refresh_ref)
            raise
        if existing is not None:
            for reference in (existing.access_token_secret_ref, existing.refresh_token_secret_ref):
                if reference is not None:
                    await self._token_vault.delete(reference)
        return connection


class DisconnectSocialConnection:
    def __init__(
        self,
        oauth_provider: OAuthProvider,
        token_vault: TokenVault,
        unit_of_work: ConnectionUnitOfWork,
    ) -> None:
        self._oauth_provider = oauth_provider
        self._token_vault = token_vault
        self._unit_of_work = unit_of_work

    async def execute(self, data: DisconnectSocialConnectionInput) -> ConnectionRecord:
        async with self._unit_of_work:
            connection = await self._unit_of_work.connections.find_by_id(data.connection_id)
            if connection is None or connection.creator_id != data.creator_id:
                raise OAuthStateError("Social connection was not found")
            if connection.provider != self._oauth_provider.provider:
                raise ValueError("OAuth provider does not match the social connection")
            if connection.access_token_secret_ref is not None and is_verified_connection(
                connection,
                account_relation_valid=(
                    await self._unit_of_work.connections.linked_account_identity(connection)
                    is not None
                ),
            ):
                access_token = await self._token_vault.retrieve(connection.access_token_secret_ref)
                if access_token is not None:
                    await self._oauth_provider.revoke(access_token)
            disconnected = await self._unit_of_work.connections.disconnect(connection.id)
            await self._unit_of_work.commit()
        if connection.access_token_secret_ref is not None:
            await self._token_vault.delete(connection.access_token_secret_ref)
        if connection.refresh_token_secret_ref is not None:
            await self._token_vault.delete(connection.refresh_token_secret_ref)
        return disconnected
