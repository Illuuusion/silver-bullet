"""Pilot email proof orchestration; delivery occurs after the challenge commits."""

from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from app.identity.application import CompleteLoginChallenge, IdentityService
from app.identity.contracts import (
    AuthenticationFailed,
    IdentityUnitOfWork,
    IssuedSession,
    UserStatus,
)
from app.identity.security import aware_now, digest, normalize_email


class MailUnavailable(Exception):
    """Safe provider failure; never carries provider response or message contents."""


class AbuseControlUnavailable(Exception):
    pass


@dataclass(frozen=True)
class SignInMail:
    recipient: str = field(repr=False)
    url: str = field(repr=False)
    language: str = "en"
    ttl_seconds: int = 600


class EmailSender(Protocol):
    async def send(self, mail: SignInMail) -> None: ...


class SignInMailQueue(Protocol):
    """Stage delivery in the challenge's transaction; never perform network I/O."""

    async def enqueue(self, challenge_id: UUID, mail: SignInMail) -> None: ...


class AuthRateLimiter(Protocol):
    async def allow(self, key: str, limit: int, window_seconds: int) -> bool: ...


@dataclass(frozen=True)
class EmailPolicy:
    allowlist: frozenset[str] = field(repr=False)
    web_origin: str
    ttl_seconds: int = 600
    email_limit: int = 3
    source_limit: int = 20
    complete_limit: int = 5
    window_seconds: int = 600


class EmailAuthentication:
    def __init__(
        self,
        uow: IdentityUnitOfWork,
        delivery: SignInMailQueue,
        limiter: AuthRateLimiter,
        policy: EmailPolicy,
    ) -> None:
        self.uow, self.delivery, self.limiter, self.policy = uow, delivery, limiter, policy

    async def start(self, email: str, binding: str, source: str, language: str) -> None:
        try:
            subject = normalize_email(email)
        except ValueError:
            subject = "invalid"
        source_allowed = await self.limiter.allow(
            "source:" + digest("auth-source", source),
            self.policy.source_limit,
            self.policy.window_seconds,
        )
        email_allowed = await self.limiter.allow(
            "email:" + digest("auth-email", subject),
            self.policy.email_limit,
            self.policy.window_seconds,
        )
        if not source_allowed or not email_allowed or subject not in self.policy.allowlist:
            return
        async with self.uow:
            repository = self.uow.identities
            await repository.lock_email(subject)
            identity = await repository.find_email_identity(subject)
            if identity is not None:
                user = await repository.get_user(identity.user_id)
                if user is None or user.status != UserStatus.ACTIVE:
                    return
            now = aware_now()
            await repository.invalidate_challenges(subject, digest("binding", binding), now)
            issued = await IdentityService(repository).create_login_challenge(
                subject, browser_binding=binding, ttl_seconds=self.policy.ttl_seconds, now=now
            )
            await self.delivery.enqueue(
                issued.challenge.id,
                SignInMail(
                    subject,
                    self.policy.web_origin + "/auth/email/callback?token=" + issued.secret,
                    language,
                    self.policy.ttl_seconds,
                )
            )
            await self.uow.commit()

    async def complete(self, token: str, binding: str, previous_session: str = "") -> IssuedSession:
        if not await self.limiter.allow(
            "complete:" + digest("auth-complete", token),
            self.policy.complete_limit,
            self.policy.window_seconds,
        ):
            raise AuthenticationFailed
        return await CompleteLoginChallenge(self.uow).execute(
            token,
            binding,
            "Creator",
            allowed_emails=self.policy.allowlist,
            previous_session=previous_session,
        )
