"""Deterministic Level 5 wording for already validated canonical Decisions."""

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict

from app.analytics.metric_horizons import MetricHorizon
from app.decision.decision import (
    AbstentionReason,
    ContentObservation,
    DecisionOutputV1,
    DecisionStatus,
    ExperimentVariable,
    PerformanceObservation,
    PresenceCondition,
    UncertaintyKind,
)
from app.decision.outcome import (
    DecisionOutcomeEvaluation,
    Direction,
    DispositionStatus,
    OutcomeStatus,
    ProtocolStatus,
    trial_horizon_reached,
)

PRESENTATION_POLICY = "creator-decision-view-v1"
CURRENT_SELECTION_POLICY = "creator-current-decision-v1"

STATUS_LABEL = {
    DecisionStatus.GENERIC_IDEATION: "Generic idea",
    DecisionStatus.WEAK_EVIDENCE_EXPERIMENT: "Experiment based on limited evidence",
    DecisionStatus.PERSONALIZED_EXPERIMENT: "Personalized experiment",
    DecisionStatus.ABSTAIN: "No experiment recommended",
}
UNCERTAINTY_COPY = {
    UncertaintyKind.MISSING_EVIDENCE: "Some relevant evidence is missing.",
    UncertaintyKind.SEMANTIC_UNMEASURED: "Some content labels have not been human validated.",
    UncertaintyKind.CONTRADICTION: "The available evidence points in different directions.",
    UncertaintyKind.SPARSE_COHORT: "The comparable group is small.",
    UncertaintyKind.OMITTED_CONTEXT: "This Decision used a bounded subset of available history.",
    UncertaintyKind.RECENCY: "The available evidence may be old.",
    UncertaintyKind.PRODUCER_COMPATIBILITY: "Evidence from different producers was excluded.",
    UncertaintyKind.LIMITED_EVIDENCE: "There is limited creator specific evidence so far.",
}
ABSTENTION_COPY = {
    AbstentionReason.INSUFFICIENT_EVIDENCE: "Not enough eligible evidence for an experiment.",
    AbstentionReason.UNSUPPORTED_GOAL: "The requested goal has no supported success measure.",
    AbstentionReason.CONTRADICTORY_EVIDENCE: "Eligible evidence points in different directions.",
    AbstentionReason.NO_ALLOWED_SUCCESS_MEASURE: "No eligible success measure is available.",
    AbstentionReason.CONTEXT_POLICY_MISMATCH: "This context does not permit an experiment.",
}
IDEA_COPY = {
    "explain_a_common_process": "Explain a common process",
    "answer_a_common_question": "Answer a common question",
    "demonstrate_a_simple_technique": "Demonstrate a simple technique",
}
VARIABLE_COPY = {
    ExperimentVariable.HOOK_PRESENCE: "Opening hook",
    ExperimentVariable.CTA_PRESENCE: "Call to action",
}
LIFECYCLE_COPY = {
    OutcomeStatus.PENDING_EXECUTION: "The experiment plan is being prepared.",
    OutcomeStatus.PENDING_PUBLICATION: "The planned trials are waiting for publication links.",
    OutcomeStatus.PENDING_MATURITY: "Some published trials have not reached the horizon.",
    OutcomeStatus.MISSING_OBSERVATION: "Some trials have no eligible metric snapshot yet.",
    OutcomeStatus.PARTIALLY_EVALUATED: "Some trials were measured; comparison is incomplete.",
    OutcomeStatus.NOT_EVALUABLE: "Protocol changed or abandoned; no comparison is available.",
    OutcomeStatus.EVALUATED: "Observed comparison only. This result is descriptive, not causal.",
}
EVALUATION_PENDING_COPY = "All trials reached the horizon; outcome evaluation is pending."
PROTOCOL_COPY = {
    ProtocolStatus.ON_PROTOCOL: "The execution follows the recorded experiment plan.",
    ProtocolStatus.DEVIATED: "A deviation from the experiment plan was recorded.",
    ProtocolStatus.ABANDONED: "The experiment was abandoned.",
}
DIRECTION_COPY = {
    Direction.TREATMENT_HIGHER: "The treatment group had a higher observed median.",
    Direction.CONTROL_HIGHER: "The control group had a higher observed median.",
    Direction.EQUAL: "The observed medians were equal.",
    Direction.UNAVAILABLE: "No complete comparison is available.",
}


class ViewModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EvidenceDisplayV1(ViewModel):
    kind: str
    description: str
    artifact_id: UUID
    metric: str | None = None
    horizon: str | None = None
    direction: str | None = None
    validation: str | None = None


class ExperimentDisplayV1(ViewModel):
    variable: str
    variable_label: str
    control_condition: str
    control_label: str
    treatment_condition: str
    treatment_label: str
    success_metric: str
    horizon: str
    success_measure_label: str
    trial_count: int
    review_rule: str
    review_rule_label: str


class TrialDisplayV1(ViewModel):
    trial_number: int
    condition: str
    presence: str
    content_item_id: UUID | None = None
    published_at: AwareDatetime | None = None
    platform: str | None = None
    caption: str | None = None


class OutcomeDisplayV1(ViewModel):
    lifecycle_status: OutcomeStatus | Literal["evaluation_pending"]
    canonical_evaluation_status: OutcomeStatus | None
    message: str
    descriptive_only: Literal[True] = True
    metric: str
    horizon: str
    measured_trials: int
    control_median: Decimal | None = None
    treatment_median: Decimal | None = None
    difference: Decimal | None = None
    ratio: Decimal | None = None
    direction: Direction = Direction.UNAVAILABLE
    direction_label: str | None = None
    evaluation_id: UUID | None = None
    evaluation_at: AwareDatetime | None = None
    available_at: AwareDatetime | None = None
    snapshot_ids: tuple[UUID, ...] = ()
    pinned_publication_times: tuple[AwareDatetime, ...] = ()
    measurement_policy: str | None = None


class ExecutionProtocolDisplayV1(ViewModel):
    status: ProtocolStatus
    message: str
    deviation_available_at: AwareDatetime | None = None


class CreatorDecisionViewV1(ViewModel):
    schema_version: Literal[1] = 1
    presentation_policy: str = PRESENTATION_POLICY
    draft_id: UUID | None = None
    decision_id: UUID
    social_account_id: UUID
    available_at: AwareDatetime
    canonical_status: DecisionStatus
    status_label: str
    headline: str
    evidence_summary: str
    evidence: tuple[EvidenceDisplayV1, ...]
    uncertainties: tuple[str, ...]
    uncertainty_kinds: tuple[UncertaintyKind, ...]
    limitations: tuple[str, ...]
    limitation_kinds: tuple[UncertaintyKind, ...]
    action: str | None
    experiment: ExperimentDisplayV1 | None
    abstention_reason: AbstentionReason | None
    disposition: DispositionStatus | None
    can_accept: bool
    can_reject: bool
    execution_id: UUID | None
    execution_protocol: ExecutionProtocolDisplayV1 | None
    trials: tuple[TrialDisplayV1, ...]
    linked_trials: int
    outcome: OutcomeDisplayV1 | None


class CurrentDecisionResponseV1(ViewModel):
    schema_version: Literal[1] = 1
    selection_policy: str = CURRENT_SELECTION_POLICY
    state: Literal["decision", "no_decision"]
    message: str | None
    decision: CreatorDecisionViewV1 | None


def _condition_label(variable: ExperimentVariable, condition: PresenceCondition) -> str:
    noun = "opening hook" if variable == ExperimentVariable.HOOK_PRESENCE else "call to action"
    return f"{'With' if condition == PresenceCondition.PRESENT else 'Without'} the tested {noun}"


def _evidence(output: DecisionOutputV1) -> tuple[EvidenceDisplayV1, ...]:
    result: list[EvidenceDisplayV1] = []
    for observation in output.observations:
        ref = observation.evidence_ref
        if isinstance(observation, ContentObservation):
            label = observation.attribute.value.replace("_", " ")
            description = f"Recorded content attribute: {label} = {observation.value}."
            metric = horizon = direction = None
        elif isinstance(observation, PerformanceObservation):
            description = (
                f"A validated historical comparison placed this content {observation.direction} "
                f"the median for {observation.metric.value} at {observation.horizon.value}."
            )
            metric, horizon, direction = (
                observation.metric.value,
                observation.horizon.value,
                observation.direction,
            )
        else:
            feature = observation.feature.replace("_", " ")
            description = (
                f"A descriptive, non-causal association for {feature} and "
                f"{observation.metric.value} at {observation.horizon.value} "
                f"was {observation.direction}."
            )
            metric, horizon, direction = (
                observation.metric.value,
                observation.horizon.value,
                observation.direction,
            )
        result.append(
            EvidenceDisplayV1(
                kind=ref.kind.value,
                description=description,
                artifact_id=ref.artifact_id,
                metric=metric,
                horizon=horizon,
                direction=direction,
                validation="validated Decision observation",
            )
        )
    seen = {(item.kind, item.artifact_id) for item in result}
    experiment = output.experiment_proposal
    if experiment is not None:
        for ref in experiment.evidence_refs:
            if (ref.kind.value, ref.artifact_id) not in seen:
                result.append(
                    EvidenceDisplayV1(
                        kind=ref.kind.value,
                        description="A canonical evidence artifact cited for this test.",
                        artifact_id=ref.artifact_id,
                        validation="cited by the validated Decision",
                    )
                )
                seen.add((ref.kind.value, ref.artifact_id))
    return tuple(result)


def present(
    *,
    decision_id: UUID,
    social_account_id: UUID,
    available_at: datetime,
    output: DecisionOutputV1,
    disposition: str | None,
    execution_id: UUID | None = None,
    trials: tuple[TrialDisplayV1, ...] = (),
    evaluation: DecisionOutcomeEvaluation | None = None,
    protocol_status: str | None = None,
    deviation_status: str | None = None,
    deviation_available_at: datetime | None = None,
    as_of: datetime | None = None,
) -> CreatorDecisionViewV1:
    status = output.status
    experiment = output.experiment_proposal
    # Keep the two canonical origins separate; enum declaration order is stable.
    limitation_kinds = tuple(
        kind for kind in UncertaintyKind
        if experiment is not None and kind in experiment.limitations
    )
    execution_protocol = None
    if execution_id is not None:
        effective_protocol = ProtocolStatus(
            deviation_status or protocol_status or ProtocolStatus.ON_PROTOCOL
        )
        execution_protocol = ExecutionProtocolDisplayV1(
            status=effective_protocol,
            message=PROTOCOL_COPY[effective_protocol],
            deviation_available_at=deviation_available_at,
        )
    if status == DecisionStatus.GENERIC_IDEATION:
        assert output.generic_idea is not None
        headline = IDEA_COPY[output.generic_idea.concept]
        evidence_summary = (
            "A general idea, not based on your performance history. "
            "No measured success expectation."
        )
        action = headline
    elif status == DecisionStatus.ABSTAIN:
        assert output.abstention_reason is not None
        headline = "No experiment recommended yet"
        evidence_summary = ABSTENTION_COPY[output.abstention_reason]
        action = None
    else:
        assert experiment is not None
        headline = f"Test {VARIABLE_COPY[experiment.variable].lower()} presence"
        evidence_summary = (
            "Limited evidence — worth testing, with uncertainty visible below."
            if status == DecisionStatus.WEAK_EVIDENCE_EXPERIMENT
            else "Selected historical evidence showed a descriptive pattern worth testing."
        )
        control = _condition_label(experiment.variable, experiment.control_condition).lower()
        treatment = _condition_label(experiment.variable, experiment.treatment_condition).lower()
        action = f"Compare {control} with {treatment}."
    detail = None
    if experiment is not None:
        detail = ExperimentDisplayV1(
            variable=experiment.variable.value,
            variable_label=VARIABLE_COPY[experiment.variable],
            control_condition=experiment.control_condition.value,
            control_label=_condition_label(experiment.variable, experiment.control_condition),
            treatment_condition=experiment.treatment_condition.value,
            treatment_label=_condition_label(experiment.variable, experiment.treatment_condition),
            success_metric=experiment.success_measure.metric,
            horizon=experiment.success_measure.horizon,
            success_measure_label=(
                f"{experiment.success_measure.metric.capitalize()} "
                f"after {experiment.success_measure.horizon}"
            ),
            trial_count=experiment.trial_count,
            review_rule=experiment.review_rule,
            review_rule_label="Review after every planned trial reaches the measurement horizon.",
        )
    outcome = None
    if experiment is not None and disposition == "accepted":
        cutoff = as_of or available_at
        lifecycle = (
            evaluation.lifecycle_status
            if evaluation
            else OutcomeStatus.PENDING_EXECUTION
            if execution_id is None
            else OutcomeStatus.NOT_EVALUABLE
            if protocol_status in ("deviated", "abandoned") or deviation_status is not None
            else OutcomeStatus.PENDING_PUBLICATION
            if len([t for t in trials if t.content_item_id]) < len(trials)
            else OutcomeStatus.PENDING_MATURITY
            if any(
                t.published_at is not None
                and not trial_horizon_reached(
                    t.published_at, MetricHorizon(experiment.success_measure.horizon), cutoff
                )
                for t in trials
            )
            else "evaluation_pending"
        )
        message = (
            EVALUATION_PENDING_COPY
            if lifecycle == "evaluation_pending"
            else "The experiment was abandoned; no normal comparison is available."
            if lifecycle == OutcomeStatus.NOT_EVALUABLE and deviation_status == "abandoned"
            else "The experiment deviated from its plan; no normal comparison is available."
            if lifecycle == OutcomeStatus.NOT_EVALUABLE and deviation_status == "deviated"
            else LIFECYCLE_COPY[lifecycle]
        )
        outcome = OutcomeDisplayV1(
            lifecycle_status=lifecycle,
            canonical_evaluation_status=evaluation.lifecycle_status if evaluation else None,
            message=message,
            metric=experiment.success_measure.metric,
            horizon=experiment.success_measure.horizon,
            measured_trials=len(evaluation.trial_outcomes) if evaluation else 0,
            control_median=evaluation.control_median if evaluation else None,
            treatment_median=evaluation.treatment_median if evaluation else None,
            difference=evaluation.difference if evaluation else None,
            ratio=evaluation.ratio if evaluation else None,
            direction=evaluation.direction if evaluation else Direction.UNAVAILABLE,
            direction_label=DIRECTION_COPY[evaluation.direction]
            if evaluation and lifecycle == OutcomeStatus.EVALUATED
            else None,
            evaluation_id=evaluation.evaluation_id if evaluation else None,
            evaluation_at=evaluation.evaluation_at if evaluation else None,
            available_at=evaluation.available_at if evaluation else None,
            snapshot_ids=tuple(t.snapshot_id for t in evaluation.trial_outcomes)
            if evaluation
            else (),
            pinned_publication_times=tuple(t.published_at for t in evaluation.trial_outcomes)
            if evaluation
            else (),
            measurement_policy=evaluation.trial_outcomes[0].measurement_policy
            if evaluation and evaluation.trial_outcomes
            else None,
        )
    actionable = experiment is not None and disposition is None
    return CreatorDecisionViewV1(
        decision_id=decision_id,
        social_account_id=social_account_id,
        available_at=available_at,
        canonical_status=status,
        status_label=STATUS_LABEL[status],
        headline=headline,
        evidence_summary=evidence_summary,
        evidence=_evidence(output),
        uncertainties=tuple(UNCERTAINTY_COPY[u.kind] for u in output.uncertainties),
        uncertainty_kinds=tuple(u.kind for u in output.uncertainties),
        limitations=tuple(UNCERTAINTY_COPY[kind] for kind in limitation_kinds),
        limitation_kinds=limitation_kinds,
        action=action,
        experiment=detail,
        abstention_reason=output.abstention_reason,
        disposition=DispositionStatus(disposition) if disposition else None,
        can_accept=actionable,
        can_reject=actionable,
        execution_id=execution_id,
        execution_protocol=execution_protocol,
        trials=trials,
        linked_trials=sum(t.content_item_id is not None for t in trials),
        outcome=outcome,
    )
