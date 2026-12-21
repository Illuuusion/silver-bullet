from datetime import datetime
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from app.social.application.connection_dtos import (
    AuthorizationRequest,
    AuthorizationResult,
    ConnectionRecord,
    OAuthState,
)


class AuthorizationUrl(Protocol):
    @property
    def url(self) -> str: ...


class OAuthProvider(Protocol):
    @property
    def provider(self) -> str: ...

    async def build_authorization_request(
        self, request: AuthorizationRequest
    ) -> AuthorizationUrl: ...

    async def exchange_code(
        self, authorization_code: str, redirect_uri: str
    ) -> AuthorizationResult: ...

    async def refresh_token(self, refresh_token: str) -> AuthorizationResult: ...

    async def revoke(self, access_token: str) -> None: ...


class OAuthStateStore(Protocol):
    async def create(self, state: OAuthState) -> None: ...

    async def consume(self, value: str, *, now: datetime) -> OAuthState | None: ...


class TokenVault(Protocol):
    async def store(self, secret: str) -> str: ...

    async def replace(self, reference: str, secret: str) -> str: ...

    async def retrieve(self, reference: str) -> str | None: ...

    async def delete(self, reference: str) -> None: ...


class SocialConnectionRepository(Protocol):
    async def find_by_id(self, connection_id: UUID) -> ConnectionRecord | None: ...

    async def find_by_provider_subject(
        self, provider: str, provider_subject_id: str, provider_issuer: str | None = None
    ) -> ConnectionRecord | None: ...

    async def create_active(
        self,
        *,
        creator_id: UUID,
        provider: str,
        provider_subject_id: str,
        provider_issuer: str | None = None,
        granted_scopes: tuple[str, ...],
        access_token_secret_ref: str,
        refresh_token_secret_ref: str | None,
        access_token_expires_at: datetime | None,
        refresh_token_expires_at: datetime | None,
    ) -> ConnectionRecord: ...

    async def activate(
        self,
        connection_id: UUID,
        *,
        granted_scopes: tuple[str, ...],
        access_token_secret_ref: str,
        refresh_token_secret_ref: str | None,
        access_token_expires_at: datetime | None,
        refresh_token_expires_at: datetime | None,
    ) -> ConnectionRecord: ...

    async def link_account(self, connection: ConnectionRecord, social_account_id: UUID) -> None: ...

    async def linked_account_identity(self, connection: ConnectionRecord) -> str | None: ...

    async def disconnect(self, connection_id: UUID) -> ConnectionRecord: ...


class ConnectionUnitOfWork(Protocol):
    @property
    def connections(self) -> SocialConnectionRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...
