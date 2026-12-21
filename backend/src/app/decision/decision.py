"""Closed offline Decision V1 claims with deterministic context-backed validation."""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.analytics.comparable_measurements import ComparableRawMetric, DerivedComparableMetric
from app.analytics.metric_horizons import MetricHorizon
from app.decision.context import (
    DecisionContextV1,
    RoutingStatus,
    SemanticValidationStatus,
    SuccessMeasure,
)
from app.decision.wire import DecisionEvidenceRef

SCHEMA_VERSION = 1
VALIDATION_VERSION = "decision-v1-policy-2"
PROMPT_VERSION = "decision-v1-prompt-4"
CONFIG_VERSION = "decision-v1-local-2"


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class DecisionStatus(StrEnum):
    GENERIC_IDEATION = "generic_ideation"
    WEAK_EVIDENCE_EXPERIMENT = "weak_evidence_experiment"
    PERSONALIZED_EXPERIMENT = "personalized_experiment"
    ABSTAIN = "abstain"


class AbstentionReason(StrEnum):
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    UNSUPPORTED_GOAL = "unsupported_goal"
    CONTRADICTORY_EVIDENCE = "contradictory_evidence"
    NO_ALLOWED_SUCCESS_MEASURE = "no_allowed_success_measure"
    CONTEXT_POLICY_MISMATCH = "context_policy_mismatch"


class ContentAttribute(StrEnum):
    HOOK_PRESENT = "hook_present"
    CTA_PRESENT = "call_to_action_present"
    PRIMARY_TOPIC = "primary_topic"


class ContentObservation(Closed):
    claim_type: Literal["content_attribute"]
    evidence_ref: DecisionEvidenceRef
    attribute: ContentAttribute
    value: bool | str


class PerformanceObservation(Closed):
    claim_type: Literal["performance_comparison"]
    evidence_ref: DecisionEvidenceRef
    metric: ComparableRawMetric | DerivedComparableMetric
    horizon: MetricHorizon
    comparison: Literal["target_vs_historical_median"]
    direction: Literal["above", "below", "equal"]


class AssociationObservation(Closed):
    claim_type: Literal["descriptive_association"]
    evidence_ref: DecisionEvidenceRef
    feature: Literal["hook.present", "call_to_action.present", "primary_topic"]
    metric: ComparableRawMetric | DerivedComparableMetric
    horizon: MetricHorizon
    direction: Literal["positive", "negative", "neutral", "unavailable"]
    descriptive_only: Literal[True]


Observation = Annotated[
    ContentObservation | PerformanceObservation | AssociationObservation,
    Field(discriminator="claim_type"),
]


class InterpretationKind(StrEnum):
    WORTH_TESTING = "worth_testing"
    POSSIBLE_PATTERN = "possible_pattern"
    CONFLICTING_EVIDENCE = "conflicting_evidence"
    INSUFFICIENT_SUPPORT = "insufficient_support"
    NON_CAUSAL_ASSOCIATION = "non_causal_association"


class Interpretation(Closed):
    kind: InterpretationKind
    observation_indices: tuple[int, ...] = Field(max_length=5)
    qualification: Literal["descriptive_only", "limited_evidence"]


class UncertaintyKind(StrEnum):
    MISSING_EVIDENCE = "missing_evidence"
    SEMANTIC_UNMEASURED = "semantic_unmeasured"
    CONTRADICTION = "contradiction"
    SPARSE_COHORT = "sparse_cohort"
    OMITTED_CONTEXT = "omitted_context"
    RECENCY = "recency"
    PRODUCER_COMPATIBILITY = "producer_compatibility"
    LIMITED_EVIDENCE = "limited_evidence"


class Uncertainty(Closed):
    kind: UncertaintyKind


class ContextBounds(Closed):
    semantic_validation_status: SemanticValidationStatus
    context_is_bounded: bool
    contradictory_associations: bool


class GenericIdeaV1(Closed):
    concept: Literal[
        "explain_a_common_process",
        "answer_a_common_question",
        "demonstrate_a_simple_technique",
    ]
    objective: Literal["inform", "demonstrate"]
    non_personalized: Literal[True]


class ExperimentVariable(StrEnum):
    HOOK_PRESENCE = "hook_presence"
    CTA_PRESENCE = "cta_presence"


class PresenceCondition(StrEnum):
    ABSENT = "absent"
    PRESENT = "present"


class RationaleKind(StrEnum):
    DESCRIPTIVE_ASSOCIATION = "descriptive_association"
    PERFORMANCE_COMPARISON = "performance_comparison"
    EXPLORATORY = "exploratory"


class Experiment(Closed):
    variable: ExperimentVariable
    control_condition: PresenceCondition
    treatment_condition: PresenceCondition
    success_measure: SuccessMeasure
    trial_count: int = Field(ge=2, le=10)
    review_rule: Literal["after_all_trials_reach_horizon"]
    evidence_refs: tuple[DecisionEvidenceRef, ...] = Field(min_length=1, max_length=5)
    rationale_kind: RationaleKind
    limitations: tuple[UncertaintyKind, ...] = Field(min_length=1, max_length=5)

    @model_validator(mode="after")
    def operational_comparator(self) -> "Experiment":
        if self.control_condition == self.treatment_condition:
            raise ValueError("control and treatment must differ")
        return self


class DecisionBrief(Closed):
    variable: ExperimentVariable
    treatment_condition: PresenceCondition
    content_objective: Literal["explain", "demonstrate"]


class DecisionOutputV1(Closed):
    schema_version: Literal[1] = SCHEMA_VERSION
    context_fingerprint: str
    status: DecisionStatus
    context_bounds: ContextBounds
    generic_idea: GenericIdeaV1 | None
    observations: tuple[Observation, ...] = Field(max_length=8)
    interpretations: tuple[Interpretation, ...] = Field(max_length=5)
    uncertainties: tuple[Uncertainty, ...] = Field(max_length=8)
    experiment_proposal: Experiment | None
    optional_content_brief: DecisionBrief | None
    abstention_reason: AbstentionReason | None

    @model_validator(mode="after")
    def exact_status_shape(self) -> "DecisionOutputV1":
        if self.status == DecisionStatus.GENERIC_IDEATION:
            if (
                self.generic_idea is None
                or self.experiment_proposal is not None
                or self.optional_content_brief is not None
                or self.abstention_reason is not None
                or self.observations
                or self.interpretations
            ):
                raise ValueError("invalid generic ideation shape")
        elif self.status == DecisionStatus.ABSTAIN:
            if (
                self.abstention_reason is None
                or not self.uncertainties
                or self.generic_idea is not None
                or self.experiment_proposal is not None
                or self.optional_content_brief is not None
                or self.observations
                or self.interpretations
            ):
                raise ValueError("invalid abstention shape")
        elif (
            self.experiment_proposal is None
            or self.generic_idea is not None
            or self.abstention_reason is not None
        ):
            raise ValueError("experiment status requires exactly one experiment")
        return self


class Sampling(Closed):
    temperature: Literal[0] = 0
    num_predict: Literal[1600] = 1600


class Producer(Closed):
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    model_digest: str | None = None
    runtime: str = Field(min_length=1)
    prompt_version: Literal["decision-v1-prompt-4"] = PROMPT_VERSION
    config_version: Literal["decision-v1-local-2"] = CONFIG_VERSION
    validation_version: Literal["decision-v1-policy-2"] = VALIDATION_VERSION
    sampling: Sampling = Sampling()


class DecisionInsertV1(Closed):
    decision_id: UUID
    generated_at: datetime
    creator_id: UUID
    social_account_id: UUID
    context_json: str
    model_context_json: str
    output: DecisionOutputV1
    producer: Producer
    attempt_count: int = Field(ge=1, le=2)


class DecisionV1(DecisionInsertV1):
    available_at: AwareDatetime


class DecisionValidationError(ValueError):
    pass


def _direction(value: Decimal) -> str:
    return "positive" if value > 0 else "negative" if value < 0 else "neutral"


def _omitted(context: DecisionContextV1) -> bool:
    coverage = context.coverage_evidence
    return any(
        limit.omitted_count > 0
        for limit in (coverage.content, coverage.performance, coverage.associations)
    )


def _validate_observation(context: DecisionContextV1, item: Observation) -> None:
    ref = item.evidence_ref.context_ref()
    if ref not in context.allowed_evidence_refs:
        raise DecisionValidationError("unknown or non-citable evidence reference")
    if isinstance(item, ContentObservation):
        row = next((row for row in context.recent_content if row.semantic_ref == ref), None)
        if row is None:
            raise DecisionValidationError("content attribute requires exact semantic evidence")
        expected = getattr(row, item.attribute.value)
        if expected is None or type(item.value) is not type(expected) or item.value != expected:
            raise DecisionValidationError("content attribute differs from context")
    elif isinstance(item, PerformanceObservation):
        row = next((row for row in context.performance_evidence if row.ref == ref), None)
        if row is None or item.metric != row.metric or item.horizon != row.horizon:
            raise DecisionValidationError("performance claim does not match referenced artifact")
        difference = Decimal(row.target_value) - Decimal(row.historical_median)
        direction = "above" if difference > 0 else "below" if difference < 0 else "equal"
        if item.direction != direction:
            raise DecisionValidationError("performance direction differs from context")
    else:
        row = next((row for row in context.association_evidence if row.ref == ref), None)
        if row is None or (item.feature, item.metric, item.horizon) != (
            row.feature,
            row.metric,
            row.horizon,
        ):
            raise DecisionValidationError("association claim does not match referenced artifact")
        direction = (
            "unavailable"
            if row.median_difference is None
            else _direction(Decimal(row.median_difference))
        )
        if item.direction != direction or not row.descriptive_only:
            raise DecisionValidationError("association direction differs from context")


def _validate_abstention(context: DecisionContextV1, reason: AbstentionReason) -> None:
    goal = context.creator_goal
    if reason == AbstentionReason.NO_ALLOWED_SUCCESS_MEASURE:
        valid = not context.allowed_success_measures
    elif reason == AbstentionReason.CONTRADICTORY_EVIDENCE:
        valid = context.evidence_quality.contradictory_associations
    elif reason == AbstentionReason.INSUFFICIENT_EVIDENCE:
        valid = context.routing_status != RoutingStatus.PERSONALIZED_EXPERIMENT_READY
    elif reason == AbstentionReason.CONTEXT_POLICY_MISMATCH:
        valid = context.routing_status == RoutingStatus.ABSTAIN
    else:
        valid = bool(
            goal
            and goal.target_metric
            and goal.target_horizon
            and not any(
                measure.metric == goal.target_metric and measure.horizon == goal.target_horizon
                for measure in context.allowed_success_measures
            )
        )
    if not valid:
        raise DecisionValidationError("abstention reason contradicts context")


def validate_decision(context: DecisionContextV1, output: DecisionOutputV1) -> None:
    """Accept only claims whose complete meaning is proven by the sealed context."""
    try:
        output = DecisionOutputV1.model_validate(output.model_dump(mode="python"))
    except ValidationError as error:
        raise DecisionValidationError("invalid Decision shape") from error
    if output.context_fingerprint != context.context_fingerprint:
        raise DecisionValidationError("context fingerprint mismatch")
    allowed_statuses = {
        RoutingStatus.GENERIC_ONLY: {DecisionStatus.GENERIC_IDEATION, DecisionStatus.ABSTAIN},
        RoutingStatus.WEAK_EVIDENCE_EXPERIMENT: {
            DecisionStatus.WEAK_EVIDENCE_EXPERIMENT,
            DecisionStatus.ABSTAIN,
        },
        RoutingStatus.PERSONALIZED_EXPERIMENT_READY: {
            DecisionStatus.PERSONALIZED_EXPERIMENT,
            DecisionStatus.WEAK_EVIDENCE_EXPERIMENT,
            DecisionStatus.ABSTAIN,
        },
        RoutingStatus.ABSTAIN: {DecisionStatus.ABSTAIN},
    }
    if output.status not in allowed_statuses[context.routing_status]:
        raise DecisionValidationError("status exceeds context routing")
    expected_bounds = ContextBounds(
        semantic_validation_status=context.evidence_quality.semantic_validation_status,
        context_is_bounded=_omitted(context),
        contradictory_associations=context.evidence_quality.contradictory_associations,
    )
    if output.context_bounds != expected_bounds:
        raise DecisionValidationError("context bounds differ from sealed context")
    for item in output.observations:
        _validate_observation(context, item)
    for item in output.interpretations:
        if any(
            index < 0 or index >= len(output.observations) for index in item.observation_indices
        ):
            raise DecisionValidationError("interpretation lacks supporting observation")
        if item.kind != InterpretationKind.INSUFFICIENT_SUPPORT and not item.observation_indices:
            raise DecisionValidationError("interpretation requires observation")
        if item.kind == InterpretationKind.NON_CAUSAL_ASSOCIATION and not any(
            isinstance(output.observations[index], AssociationObservation)
            for index in item.observation_indices
        ):
            raise DecisionValidationError("association interpretation requires association fact")
        if (
            item.kind == InterpretationKind.CONFLICTING_EVIDENCE
            and not expected_bounds.contradictory_associations
        ):
            raise DecisionValidationError("conflicting interpretation requires contradiction")
    kinds = {item.kind for item in output.uncertainties}
    if (
        output.status == DecisionStatus.WEAK_EVIDENCE_EXPERIMENT
        and UncertaintyKind.LIMITED_EVIDENCE not in kinds
    ):
        raise DecisionValidationError("weak evidence requires limited-evidence uncertainty")
    if expected_bounds.contradictory_associations and UncertaintyKind.CONTRADICTION not in kinds:
        raise DecisionValidationError("contradiction must be disclosed")
    if (
        expected_bounds.semantic_validation_status == SemanticValidationStatus.UNMEASURED
        and context.evidence_quality.semantic_count
        and UncertaintyKind.SEMANTIC_UNMEASURED not in kinds
    ):
        raise DecisionValidationError("unmeasured semantic labels must be disclosed")
    if expected_bounds.context_is_bounded and UncertaintyKind.OMITTED_CONTEXT not in kinds:
        raise DecisionValidationError("context omissions must be disclosed")
    if output.status == DecisionStatus.ABSTAIN:
        assert output.abstention_reason is not None
        _validate_abstention(context, output.abstention_reason)
    experiment = output.experiment_proposal
    if experiment is not None:
        if experiment.success_measure not in context.allowed_success_measures:
            raise DecisionValidationError("unsupported success measure")
        refs = {ref.context_ref() for ref in experiment.evidence_refs}
        if not refs <= set(context.allowed_evidence_refs):
            raise DecisionValidationError("unknown experiment evidence reference")
        performance_refs = {row.ref for row in context.performance_evidence}
        association_refs = {row.ref for row in context.association_evidence}
        if not refs.intersection(performance_refs | association_refs):
            raise DecisionValidationError("experiment requires analytical evidence")
        if (
            experiment.rationale_kind == RationaleKind.DESCRIPTIVE_ASSOCIATION
            and not refs.intersection(association_refs)
        ):
            raise DecisionValidationError("association rationale requires association evidence")
        if (
            experiment.rationale_kind == RationaleKind.PERFORMANCE_COMPARISON
            and not refs.intersection(performance_refs)
        ):
            raise DecisionValidationError("performance rationale requires performance evidence")
        brief = output.optional_content_brief
        if brief and (
            brief.variable != experiment.variable
            or brief.treatment_condition != experiment.treatment_condition
        ):
            raise DecisionValidationError("brief differs from the single intervention")
