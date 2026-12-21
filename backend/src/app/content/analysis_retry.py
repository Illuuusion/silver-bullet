"""Canonical creator recovery policy. Retry is current work, never history replay."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel


class AnalysisFailure(StrEnum):
    TRANSIENT = "transient"
    TIMEOUT = "timeout"
    CANCELED = "canceled"
    TERMINATED = "terminated"
    INVALID = "invalid"
    SECURITY = "security"
    STALE = "stale"
    UNKNOWN = "unknown"


RECOVERABLE_FAILURES = frozenset(
    {
        AnalysisFailure.TRANSIENT,
        AnalysisFailure.TIMEOUT,
        AnalysisFailure.CANCELED,
        AnalysisFailure.TERMINATED,
    }
)


@dataclass(frozen=True, kw_only=True)
class AnalysisRecoveryContext:
    """Recovery identity only; referenced bytes acquire their hash at the STORED commit."""

    asset_id: UUID
    generation: int
    source_revision: int
    source_sha256: str | None = None

    def __post_init__(self) -> None:
        if self.generation < 1 or self.source_revision < 1:
            raise ValueError("Invalid recovery identity")
        if self.source_sha256 is not None and (
            len(self.source_sha256) != 64
            or any(c not in "0123456789abcdef" for c in self.source_sha256)
        ):
            raise ValueError("Invalid recovery source hash")


class RetryOutcome(StrEnum):
    STARTED = "STARTED"
    ALREADY_IN_PROGRESS = "ALREADY_IN_PROGRESS"
    ALREADY_COMPLETE = "ALREADY_COMPLETE"
    NOT_RETRYABLE = "NOT_RETRYABLE"
    STALE = "STALE"
    NOT_FOUND = "NOT_FOUND"


class AnalysisRetryResult(BaseModel):
    outcome: RetryOutcome


@dataclass(frozen=True)
class RetryFacts:
    complete: bool = False
    active: bool = False
    stale: bool = False
    supported: bool = True
    permanent: bool = False
    recoverable: bool = False


def retry_eligibility(facts: RetryFacts) -> RetryOutcome:
    if facts.stale:
        return RetryOutcome.STALE
    if facts.complete:
        return RetryOutcome.ALREADY_COMPLETE
    if facts.active:
        return RetryOutcome.ALREADY_IN_PROGRESS
    if not facts.supported or facts.permanent or not facts.recoverable:
        return RetryOutcome.NOT_RETRYABLE
    return RetryOutcome.STARTED


class AnalysisRetryPersistence(Protocol):
    async def retry_current(
        self,
        creator_id: UUID,
        account_id: UUID,
        content_id: UUID,
        expected_source: str,
    ) -> AnalysisRetryResult: ...


class RetryCurrentContentAnalysis:
    """Explicit authenticated recovery; persistence owns the atomic source fence/handoff."""

    def __init__(self, persistence: AnalysisRetryPersistence) -> None:
        self._persistence = persistence

    async def execute(
        self,
        creator_id: UUID,
        account_id: UUID,
        content_id: UUID,
        expected_source: str,
    ) -> AnalysisRetryResult:
        return await self._persistence.retry_current(
            creator_id, account_id, content_id, expected_source
        )
