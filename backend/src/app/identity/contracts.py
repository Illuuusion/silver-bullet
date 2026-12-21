"""Canonical identity contracts. No HTTP, database, or provider SDK types."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID


class UserStatus(StrEnum):
    ACTIVE = "active"
    DISABLED = "disabled"


class IdentityProvider(StrEnum):
    EMAIL = "email"
    INSTAGRAM = "instagram"


class ChallengePurpose(StrEnum):
    SIGN_IN = "sign_in"


@dataclass(frozen=True)
class User:
    id: UUID
    status: UserStatus
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class AuthIdentity:
    id: UUID
    user_id: UUID
    provider: IdentityProvider
    issuer: str
    subject: str = field(repr=False)
    email_address: str | None = field(repr=False)
    verified_at: datetime
    created_at: datetime


@dataclass(frozen=True)
class UserSession:
    id: UUID
    user_id: UUID
    secret_digest: str = field(repr=False)
    csrf_secret_digest: str = field(repr=False)
    created_at: datetime
    authenticated_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None


@dataclass(frozen=True)
class LoginChallenge:
    id: UUID
    purpose: ChallengePurpose
    subject: str = field(repr=False)
    secret_digest: str = field(repr=False)
    browser_binding_digest: str = field(repr=False)
    user_id: UUID | None
    created_at: datetime
    expires_at: datetime
    consumed_at: datetime | None = None


@dataclass(frozen=True)
class OwnedCreator:
    id: UUID
    owner_user_id: UUID
    display_name: str


@dataclass(frozen=True)
class AuthenticatedUser:
    user: User
    session: UserSession


@dataclass(frozen=True)
class AuthenticatedCreator:
    principal: AuthenticatedUser
    creator: OwnedCreator
    social_account_id: UUID | None = None


@dataclass(frozen=True)
class IssuedSession:
    session: UserSession
    secret: str = field(repr=False)


@dataclass(frozen=True)
class IssuedChallenge:
    challenge: LoginChallenge
    secret: str = field(repr=False)
    browser_binding: str = field(repr=False)


class IdentityConflict(Exception):
    """A canonical identity or owner already exists. Never includes private input."""


class AuthenticationFailed(Exception):
    pass


class IdentityRepository(Protocol):
    async def lock_email(self, subject: str) -> None: ...
    async def lock_challenge_email(self, digest: str) -> None: ...
    async def invalidate_challenges(
        self, subject: str, binding_digest: str, now: datetime
    ) -> None: ...
    async def get_onboarding(self, user_id: UUID) -> "Onboarding": ...
    async def save_onboarding(
        self, user_id: UUID, display_name: str, language: str, now: datetime
    ) -> "Onboarding": ...
    async def create_user(self, user: User) -> User: ...
    async def get_user(self, user_id: UUID, *, lock: bool = False) -> User | None: ...
    async def create_identity(self, identity: AuthIdentity) -> AuthIdentity: ...
    async def find_email_identity(self, subject: str) -> AuthIdentity | None: ...
    async def create_creator(self, creator: OwnedCreator) -> OwnedCreator: ...
    async def resolve_owned_creator(self, user_id: UUID) -> OwnedCreator | None: ...
    async def account_owned_by_creator(self, creator_id: UUID, account_id: UUID) -> bool: ...
    async def create_session(self, session: UserSession) -> UserSession: ...
    async def authenticate(self, digest: str, now: datetime) -> AuthenticatedCreator | None: ...
    async def revoke_session(self, session_id: UUID, user_id: UUID, now: datetime) -> None: ...
    async def revoke_all(self, user_id: UUID, now: datetime) -> None: ...
    async def create_challenge(self, challenge: LoginChallenge) -> LoginChallenge: ...
    async def consume_challenge(
        self, digest: str, binding_digest: str, now: datetime
    ) -> LoginChallenge | None: ...


class IdentityUnitOfWork(Protocol):
    @property
    def identities(self) -> IdentityRepository: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...
    async def commit(self) -> None: ...


class SessionCommands(Protocol):
    async def current(self, principal: AuthenticatedCreator) -> None: ...

    async def all(self, principal: AuthenticatedCreator) -> None: ...


class IdentityTransaction(Protocol):
    async def commit(self) -> None: ...


@dataclass(frozen=True)
class Onboarding:
    display_name: str
    preferred_language: str
    onboarding_completed_at: datetime | None
