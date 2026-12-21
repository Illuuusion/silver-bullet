"""Automatic replay boundary around the existing sealed-context Decision generator."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.decision.context import DecisionContextV1
from app.decision.decision import DecisionStatus
from app.decision.generate import DecisionProvider, DecisionRepository, GenerateDecision

DECISION_REFRESH_REQUESTED = "decision.refresh.requested"
# Admission bound for the existing Stage 16 first-import envelope. Never truncate
# an analytical cohort: larger accounts retain the explicit operator path.
AUTOMATIC_CONTENT_LIMIT = 50


class DecisionRefreshInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    account_id: UUID


class RefreshStatus(StrEnum):
    NOT_READY = "NOT_READY"
    NO_CHANGE = "NO_CHANGE"
    QUEUED = "QUEUED"
    COMPLETED = "COMPLETED"
    ABSTAINED = "ABSTAINED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    FAILED_PERMANENT = "FAILED_PERMANENT"


class RefreshReadiness(StrEnum):
    NO_CURRENT_REPRESENTATION = "NO_CURRENT_REPRESENTATION"
    ACCOUNT_SCOPE_TOO_LARGE = "ACCOUNT_SCOPE_TOO_LARGE"
    ACTIVE_EXPERIMENT = "ACTIVE_EXPERIMENT"
    AVAILABILITY_TRANSITION = "AVAILABILITY_TRANSITION"


@dataclass(frozen=True)
class RefreshResult:
    status: RefreshStatus
    decision_id: UUID | None = None
    readiness: RefreshReadiness | None = None
    next_available_at: datetime | None = None


class InvalidDecisionRefresh(ValueError):
    """Deterministic context/output failure; this input must be parked."""

    def __init__(self, message: str, *, next_available_at: datetime | None = None) -> None:
        super().__init__(message)
        self.next_available_at = next_available_at


class DecisionRefreshBusy(RuntimeError):
    """Another worker owns this creator; retry through the durable outbox."""


class StaleDecisionRefresh(RuntimeError):
    """Canonical facts changed during preparation/inference; retry current facts."""


class RefreshPreparation(Protocol):
    async def prepare(self, account_id: UUID) -> DecisionContextV1 | RefreshResult: ...


class RefreshCurrentDecision:
    """No routing, evidence arithmetic, prompt, or acceptance policy lives here."""

    def __init__(
        self,
        preparation: RefreshPreparation,
        provider: DecisionProvider,
        repository: DecisionRepository,
    ) -> None:
        self._preparation = preparation
        self._provider = provider
        self._repository = repository

    async def execute(self, account_id: UUID) -> RefreshResult:
        prepared = await self._preparation.prepare(account_id)
        if isinstance(prepared, RefreshResult):
            return prepared
        decision = await GenerateDecision(self._provider, self._repository)(prepared)
        return RefreshResult(
            RefreshStatus.ABSTAINED
            if decision.output.status == DecisionStatus.ABSTAIN
            else RefreshStatus.COMPLETED,
            decision.decision_id,
        )
