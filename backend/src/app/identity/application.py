"""Identity use cases. The caller's UoW owns commit/rollback; repositories only flush."""

from datetime import datetime, timedelta
from uuid import UUID, uuid4

from app.identity.contracts import (
    AuthenticatedCreator,
    AuthenticationFailed,
    AuthIdentity,
    ChallengePurpose,
    IdentityConflict,
    IdentityProvider,
    IdentityRepository,
    IdentityTransaction,
    IdentityUnitOfWork,
    IssuedChallenge,
    IssuedSession,
    LoginChallenge,
    OwnedCreator,
    User,
    UserSession,
    UserStatus,
)
from app.identity.security import (
    EMAIL_ISSUER,
    SESSION_LIFETIME_DAYS,
    aware_now,
    csrf_token,
    digest,
    new_secret,
    normalize_email,
    valid_secret,
)


class IdentityService:
    """Transaction-scoped foundation, also usable by a future verified-email flow."""

    def __init__(self, repository: IdentityRepository) -> None:
        self.repository = repository

    async def create_user(self, now: datetime | None = None) -> User:
        now = aware_now(now)
        return await self.repository.create_user(User(uuid4(), UserStatus.ACTIVE, now, now))

    async def create_auth_identity(
        self, user_id: UUID, verified_email: str, now: datetime | None = None
    ) -> AuthIdentity:
        now = aware_now(now)
        await self._active_user(user_id)
        subject = normalize_email(verified_email)
        return await self.repository.create_identity(
            AuthIdentity(
                uuid4(), user_id, IdentityProvider.EMAIL, EMAIL_ISSUER, subject, subject, now, now
            )
        )

    async def create_owned_creator(self, user_id: UUID, display_name: str) -> OwnedCreator:
        await self._active_user(user_id)
        if not display_name.strip() or len(display_name) > 255:
            raise ValueError("Invalid display name")
        return await self.repository.create_creator(OwnedCreator(uuid4(), user_id, display_name))

    async def resolve_owned_creator(self, user_id: UUID) -> OwnedCreator:
        creator = await self.repository.resolve_owned_creator(user_id)
        if creator is None:
            raise AuthenticationFailed
        return creator

    async def assert_account_owned_by_creator(self, creator_id: UUID, account_id: UUID) -> None:
        if not await self.repository.account_owned_by_creator(creator_id, account_id):
            raise AuthenticationFailed

    async def _active_user(self, user_id: UUID, *, lock: bool = False) -> User:
        user = await self.repository.get_user(user_id, lock=lock)
        if user is None or user.status != UserStatus.ACTIVE:
            raise AuthenticationFailed
        return user

    async def issue_session(self, user_id: UUID, now: datetime | None = None) -> IssuedSession:
        now = aware_now(now)
        # Serializes issuance with logout-all. Ownership is mandatory for product access.
        await self._active_user(user_id, lock=True)
        await self.resolve_owned_creator(user_id)
        secret = new_secret()
        session = await self.repository.create_session(
            UserSession(
                uuid4(),
                user_id,
                digest("session", secret),
                digest("csrf", csrf_token(secret)),
                now,
                now,
                now + timedelta(days=SESSION_LIFETIME_DAYS),
            )
        )
        return IssuedSession(session, secret)

    async def authenticate_session(
        self, secret: str, now: datetime | None = None
    ) -> AuthenticatedCreator:
        now = aware_now(now)
        if not valid_secret(secret):
            raise AuthenticationFailed
        principal = await self.repository.authenticate(digest("session", secret), now)
        if principal is None:
            raise AuthenticationFailed
        return principal

    async def revoke_current_session(
        self, principal: AuthenticatedCreator, now: datetime | None = None
    ) -> None:
        await self.repository.revoke_session(
            principal.principal.session.id, principal.principal.user.id, aware_now(now)
        )

    async def revoke_all_sessions(self, user_id: UUID, now: datetime | None = None) -> None:
        await self.repository.get_user(user_id, lock=True)
        await self.repository.revoke_all(user_id, aware_now(now))

    async def create_login_challenge(
        self,
        email: str,
        user_id: UUID | None = None,
        now: datetime | None = None,
        *,
        browser_binding: str | None = None,
        ttl_seconds: int = 600,
    ) -> IssuedChallenge:
        now = aware_now(now)
        subject = normalize_email(email)
        if user_id is not None:
            await self._active_user(user_id)
            identity = await self.repository.find_email_identity(subject)
            if identity is None or identity.user_id != user_id:
                raise AuthenticationFailed
        secret, binding = new_secret(), browser_binding or new_secret()
        if not valid_secret(binding) or not 60 <= ttl_seconds <= 600:
            raise ValueError("Invalid challenge policy")
        challenge = await self.repository.create_challenge(
            LoginChallenge(
                uuid4(),
                ChallengePurpose.SIGN_IN,
                subject,
                digest("challenge", secret),
                digest("binding", binding),
                user_id,
                now,
                now + timedelta(seconds=ttl_seconds),
            )
        )
        return IssuedChallenge(challenge, secret, binding)

    async def consume_login_challenge(
        self, secret: str, browser_binding: str, now: datetime | None = None
    ) -> LoginChallenge:
        now = aware_now(now)
        if not valid_secret(secret) or not valid_secret(browser_binding):
            raise AuthenticationFailed
        challenge = await self.repository.consume_challenge(
            digest("challenge", secret), digest("binding", browser_binding), now
        )
        if challenge is None:
            raise AuthenticationFailed
        return challenge

    async def signup_verified_email(
        self, verified_email: str, display_name: str, now: datetime | None = None
    ) -> IssuedSession:
        """Internal contract: caller supplies email verified by a trusted proof.

        Run inside a UoW; any conflict aborts the whole transaction. A duplicate
        completion returns IdentityConflict and never silently logs in as an owner.
        """
        now = aware_now(now)
        subject = normalize_email(verified_email)
        if await self.repository.find_email_identity(subject) is not None:
            raise IdentityConflict
        user = await self.create_user(now)
        await self.create_owned_creator(user.id, display_name)
        await self.create_auth_identity(user.id, subject, now)
        return await self.issue_session(user.id, now)


class CompleteVerifiedSignup:
    def __init__(self, uow: IdentityUnitOfWork) -> None:
        self.uow = uow

    async def execute(self, verified_email: str, display_name: str) -> IssuedSession:
        async with self.uow:
            issued = await IdentityService(self.uow.identities).signup_verified_email(
                verified_email, display_name
            )
            await self.uow.commit()
            return issued


class CompleteLoginChallenge:
    """Atomic single-use proof -> existing login or new owned signup -> session."""

    def __init__(self, uow: IdentityUnitOfWork) -> None:
        self.uow = uow

    async def execute(
        self,
        secret: str,
        browser_binding: str,
        display_name: str,
        *,
        allowed_emails: frozenset[str] | None = None,
        previous_session: str = "",
    ) -> IssuedSession:
        async with self.uow:
            service = IdentityService(self.uow.identities)
            await self.uow.identities.lock_challenge_email(digest("challenge", secret))
            challenge = await service.consume_login_challenge(secret, browser_binding)
            if allowed_emails is not None and challenge.subject not in allowed_emails:
                raise AuthenticationFailed
            try:
                previous = await service.authenticate_session(previous_session)
            except AuthenticationFailed:
                previous = None
            if previous is not None:
                await service.revoke_current_session(previous)
            identity = await self.uow.identities.find_email_identity(challenge.subject)
            if identity is None:
                if challenge.user_id is not None:
                    raise AuthenticationFailed
                issued = await service.signup_verified_email(challenge.subject, display_name)
            else:
                if challenge.user_id is not None and challenge.user_id != identity.user_id:
                    raise AuthenticationFailed
                issued = await service.issue_session(identity.user_id)
            await self.uow.commit()
            return issued


class EndUserSessions:
    """Explicit application transaction boundary for browser logout commands."""

    def __init__(self, service: IdentityService, transaction: IdentityTransaction) -> None:
        self.service = service
        self.transaction = transaction

    async def current(self, principal: AuthenticatedCreator) -> None:
        await self.service.revoke_current_session(principal)
        await self.transaction.commit()

    async def all(self, principal: AuthenticatedCreator) -> None:
        await self.service.revoke_all_sessions(principal.principal.user.id)
        await self.transaction.commit()
