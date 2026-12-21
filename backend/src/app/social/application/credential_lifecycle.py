"""Pure refresh planning; GET projections cannot invoke provider work."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum


class CredentialKind(StrEnum):
    SHORT_LIVED = "short_lived"
    LONG_LIVED = "long_lived"


class RefreshState(StrEnum):
    WAITING = "waiting"
    DUE = "due"
    RECOVERABLE_FAILURE = "recoverable_failure"
    RECONNECT_REQUIRED = "reconnect_required"


@dataclass(frozen=True, kw_only=True)
class CredentialLifetime:
    kind: CredentialKind
    issued_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        if (
            self.issued_at.tzinfo is None
            or self.expires_at.tzinfo is None
            or self.expires_at <= self.issued_at
        ):
            raise ValueError("Invalid credential lifetime")


@dataclass(frozen=True)
class RefreshPlan:
    state: RefreshState
    next_attempt_at: datetime | None = None


@dataclass(frozen=True, kw_only=True)
class CredentialRefreshPolicy:
    # Provider minimum and product policy are independently configurable.
    minimum_age: timedelta
    refresh_lead: timedelta = timedelta(days=15)
    retry_delay: timedelta = timedelta(hours=6)

    def provider_eligible(self, credential: CredentialLifetime, *, now: datetime) -> bool:
        if now.tzinfo is None:
            raise ValueError("Authoritative timezone-aware time required")
        return (
            credential.kind == CredentialKind.LONG_LIVED
            and credential.issued_at + self.minimum_age <= now < credential.expires_at
        )

    def __post_init__(self) -> None:
        if (
            self.minimum_age < timedelta(hours=24)
            or self.refresh_lead <= timedelta()
            or self.retry_delay <= timedelta()
        ):
            raise ValueError("Invalid refresh policy")

    def plan(
        self,
        credential: CredentialLifetime,
        *,
        now: datetime,
        last_failure_at: datetime | None = None,
    ) -> RefreshPlan:
        if now.tzinfo is None or (last_failure_at is not None and last_failure_at.tzinfo is None):
            raise ValueError("Authoritative timezone-aware time required")
        if (
            credential.kind != CredentialKind.LONG_LIVED
            or now >= credential.expires_at
            or credential.issued_at + self.minimum_age >= credential.expires_at
        ):
            return RefreshPlan(RefreshState.RECONNECT_REQUIRED)
        due = max(
            credential.issued_at + self.minimum_age,
            credential.expires_at - self.refresh_lead,
        )
        if last_failure_at is not None:
            retry = max(due, last_failure_at + self.retry_delay)
            if retry >= credential.expires_at:
                # Keep the current credential usable until expiry, but no late retry.
                return RefreshPlan(RefreshState.RECOVERABLE_FAILURE)
            if now < retry:
                return RefreshPlan(RefreshState.RECOVERABLE_FAILURE, retry)
        if now < due:
            return RefreshPlan(RefreshState.WAITING, due)
        return RefreshPlan(RefreshState.DUE, now)
