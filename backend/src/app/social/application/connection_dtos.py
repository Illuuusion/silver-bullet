from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True, kw_only=True)
class AuthorizationRequest:
    state: str
    redirect_uri: str
    scopes: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class ProviderIdentity:
    """Provider authorization principal; issuer scopes the subject to its app namespace."""

    subject_id: str
    issuer: str | None = None


@dataclass(frozen=True, kw_only=True)
class TokenSet:
    access_token: str = field(repr=False)
    refresh_token: str | None = field(repr=False)
    granted_scopes: tuple[str, ...]
    access_token_expires_at: datetime | None
    refresh_token_expires_at: datetime | None


@dataclass(frozen=True, kw_only=True)
class AuthorizationResult:
    tokens: TokenSet
    identity: ProviderIdentity
    provider_account_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class OAuthState:
    value: str = field(repr=False)
    provider: str
    creator_id: UUID
    redirect_uri: str
    expires_at: datetime
    user_id: UUID | None = None
    session_id: UUID | None = None
    purpose: str = "legacy"
    connection_id: UUID | None = None
    authorization_generation: int = 0
    browser_binding_digest: str | None = field(default=None, repr=False)


@dataclass(frozen=True, kw_only=True)
class StartSocialConnectionInput:
    creator_id: UUID
    provider: str
    redirect_uri: str
    scopes: tuple[str, ...]
    user_id: UUID | None = None
    session_id: UUID | None = None
    purpose: str = "legacy"
    connection_id: UUID | None = None
    authorization_generation: int = 0


@dataclass(frozen=True, kw_only=True)
class StartedSocialConnection:
    authorization_url: str
    state: str = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True, kw_only=True)
class CompleteSocialConnectionInput:
    provider: str
    state: str = field(repr=False)
    authorization_code: str = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class DisconnectSocialConnectionInput:
    creator_id: UUID
    connection_id: UUID


@dataclass(frozen=True, kw_only=True)
class ConnectionRecord:
    id: UUID
    creator_id: UUID
    provider: str
    provider_subject_id: str | None
    status: str
    granted_scopes: tuple[str, ...]
    access_token_secret_ref: str | None
    refresh_token_secret_ref: str | None
    authorization_generation: int = 1
    provider_issuer: str | None = None
    social_account_id: UUID | None = None
    access_token_expires_at: datetime | None = None
    credential_kind: str | None = None
    credential_issued_at: datetime | None = None
