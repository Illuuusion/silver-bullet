"""Deterministic, descriptive outcome contracts for executed Decision experiments."""

import hashlib
import json
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from enum import StrEnum
from statistics import median
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.analytics.metric_horizons import METRIC_HORIZON_AGES, MetricHorizon
from app.decision.decision import ExperimentVariable, PresenceCondition

PLAN_POLICY = "alternating-control-first-v1"
MEASUREMENT_POLICY = "forward-horizon-v1"
EVALUATION_POLICY = "decision-outcome-v1"
COMPARISON_CONTEXT = Context(prec=28, rounding=ROUND_HALF_EVEN)


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DispositionStatus(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class TrialCondition(StrEnum):
    CONTROL = "control"
    TREATMENT = "treatment"


class ProtocolStatus(StrEnum):
    ON_PROTOCOL = "on_protocol"
    DEVIATED = "deviated"
    ABANDONED = "abandoned"


class OutcomeStatus(StrEnum):
    PENDING_EXECUTION = "pending_execution"
    PENDING_PUBLICATION = "pending_publication"
    PENDING_MATURITY = "pending_maturity"
    MISSING_OBSERVATION = "missing_observation"
    PARTIALLY_EVALUATED = "partially_evaluated"
    NOT_EVALUABLE = "not_evaluable"
    EVALUATED = "evaluated"


class Direction(StrEnum):
    TREATMENT_HIGHER = "treatment_higher"
    CONTROL_HIGHER = "control_higher"
    EQUAL = "equal"
    UNAVAILABLE = "unavailable"


class DecisionDisposition(Closed):
    disposition_id: UUID
    decision_id: UUID
    creator_id: UUID
    social_account_id: UUID
    status: DispositionStatus
    decision_status: str
    reason: str | None = Field(default=None, max_length=500)
    available_at: AwareDatetime


class PlannedTrial(Closed):
    trial_id: UUID
    trial_number: int
    condition: TrialCondition
    presence: PresenceCondition


class DecisionExecution(Closed):
    execution_id: UUID
    decision_id: UUID
    creator_id: UUID
    social_account_id: UUID
    variable: ExperimentVariable
    control_condition: PresenceCondition
    treatment_condition: PresenceCondition
    metric: str
    horizon: MetricHorizon
    trial_count: int
    plan_policy: str
    fingerprint: str
    protocol_status: ProtocolStatus
    available_at: AwareDatetime
    trials: tuple[PlannedTrial, ...]


class TrialOutcome(Closed):
    trial_id: UUID
    trial_number: int
    content_id: UUID
    published_at: AwareDatetime
    condition: TrialCondition
    metric: str
    horizon: MetricHorizon
    snapshot_id: UUID
    observed_value: Decimal
    observed_at: AwareDatetime
    effective_available_at: AwareDatetime
    measurement_policy: str = MEASUREMENT_POLICY


class DecisionOutcomeEvaluation(Closed):
    evaluation_id: UUID | None
    decision_id: UUID
    execution_id: UUID | None
    evaluation_at: AwareDatetime
    available_at: AwareDatetime | None
    lifecycle_status: OutcomeStatus
    trial_outcomes: tuple[TrialOutcome, ...]
    control_median: Decimal | None
    treatment_median: Decimal | None
    difference: Decimal | None
    ratio: Decimal | None
    direction: Direction
    fingerprint: str | None
    descriptive_only: Literal[True] = True


def trial_horizon_reached(published_at: datetime, horizon: MetricHorizon, as_of: datetime) -> bool:
    """Shared Stage 13 maturity boundary for read-only progress wording."""
    return published_at + METRIC_HORIZON_AGES[horizon] <= as_of


def plan_conditions(trial_count: int) -> tuple[TrialCondition, ...]:
    if not 2 <= trial_count <= 10:
        raise ValueError("unsupported trial count")
    return tuple(
        TrialCondition.CONTROL if number % 2 else TrialCondition.TREATMENT
        for number in range(1, trial_count + 1)
    )


def fingerprint(parts: object) -> str:
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def comparison(
    outcomes: tuple[TrialOutcome, ...],
) -> tuple[Decimal, Decimal, Decimal, Decimal | None, Direction]:
    with localcontext(COMPARISON_CONTEXT):
        control = Decimal(
            median(
                row.observed_value for row in outcomes if row.condition == TrialCondition.CONTROL
            )
        )
        treatment = Decimal(
            median(
                row.observed_value for row in outcomes if row.condition == TrialCondition.TREATMENT
            )
        )
        difference = treatment - control
        ratio = treatment / control if control else None
    direction = (
        Direction.TREATMENT_HIGHER
        if difference > 0
        else Direction.CONTROL_HIGHER
        if difference < 0
        else Direction.EQUAL
    )
    return control, treatment, difference, ratio, direction
