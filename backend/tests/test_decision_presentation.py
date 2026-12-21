"""Level 5 templates preserve each canonical Decision and outcome boundary."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.decision.context import RoutingStatus
from app.decision.decision import (
    AssociationObservation,
    DecisionStatus,
    PerformanceObservation,
    Uncertainty,
    UncertaintyKind,
    validate_decision,
)
from app.decision.outcome import DecisionOutcomeEvaluation, Direction, OutcomeStatus, ProtocolStatus
from app.decision.presentation import TrialDisplayV1, present
from app.decision.wire import evidence_ref
from test_decision_v1 import context, output

NOW = datetime(2026, 9, 1, tzinfo=UTC)


def view(status: DecisionStatus):
    routing = {
        DecisionStatus.GENERIC_IDEATION: RoutingStatus.GENERIC_ONLY,
        DecisionStatus.WEAK_EVIDENCE_EXPERIMENT: RoutingStatus.WEAK_EVIDENCE_EXPERIMENT,
        DecisionStatus.PERSONALIZED_EXPERIMENT: RoutingStatus.PERSONALIZED_EXPERIMENT_READY,
        DecisionStatus.ABSTAIN: RoutingStatus.ABSTAIN,
    }[status]
    ctx = context(routing)
    decision = output(ctx, status)
    return present(
        decision_id=uuid4(),
        social_account_id=ctx.creator_scope.social_account_id,
        available_at=NOW,
        output=decision,
        disposition=None,
    )


def test_generic_is_not_personalized_or_actionable() -> None:
    result = view(DecisionStatus.GENERIC_IDEATION)
    assert "not based on your performance" in result.evidence_summary
    assert "No measured success" in result.evidence_summary
    assert result.experiment is None and not result.can_accept
    assert result.limitations == result.limitation_kinds == ()


def test_weak_and_personalized_preserve_strength_and_exact_experiment() -> None:
    weak = view(DecisionStatus.WEAK_EVIDENCE_EXPERIMENT)
    personalized = view(DecisionStatus.PERSONALIZED_EXPERIMENT)
    assert "Limited evidence" in weak.evidence_summary
    assert UncertaintyKind.LIMITED_EVIDENCE in weak.uncertainty_kinds
    assert "descriptive pattern" in personalized.evidence_summary
    assert "strong evidence" not in personalized.model_dump_json().lower()
    assert weak.experiment is not None
    assert weak.experiment.variable == "hook_presence"
    assert weak.experiment.control_condition == "absent"
    assert weak.experiment.treatment_condition == "present"
    assert weak.experiment.success_metric == "views"
    assert weak.experiment.horizon == "24h"
    assert weak.experiment.trial_count == 4
    assert weak.experiment.review_rule == "after_all_trials_reach_horizon"


def test_abstain_has_reason_and_no_fallback() -> None:
    result = view(DecisionStatus.ABSTAIN)
    assert result.abstention_reason is not None
    assert result.action is None and result.experiment is None
    assert not result.can_accept and not result.can_reject
    assert result.limitations == result.limitation_kinds == ()


@pytest.mark.parametrize("limitations", [
    (UncertaintyKind.RECENCY,),
    (UncertaintyKind.RECENCY, UncertaintyKind.SPARSE_COHORT,
     UncertaintyKind.RECENCY, UncertaintyKind.LIMITED_EVIDENCE),
])
def test_experiment_limitations_preserve_each_kind_separately(
    limitations: tuple[UncertaintyKind, ...],
) -> None:
    ctx = context(RoutingStatus.WEAK_EVIDENCE_EXPERIMENT)
    decision = output(ctx, DecisionStatus.WEAK_EVIDENCE_EXPERIMENT)
    assert decision.experiment_proposal is not None
    decision = decision.model_copy(update={
        "experiment_proposal": decision.experiment_proposal.model_copy(
            update={"limitations": limitations}
        ),
    })
    validate_decision(ctx, decision)
    result = present(
        decision_id=uuid4(), social_account_id=uuid4(), available_at=NOW,
        output=decision, disposition=None,
    )
    assert result.uncertainty_kinds == (UncertaintyKind.LIMITED_EVIDENCE,)
    assert result.limitation_kinds == tuple(kind for kind in UncertaintyKind if kind in limitations)
    assert "The available evidence may be old." in result.limitations
    assert len(result.limitations) == len(set(limitations))
    wire = result.model_dump(mode="json")
    assert "recency" in wire["limitation_kinds"]
    assert wire["limitations"] == list(result.limitations)


def test_evidence_items_use_only_canonical_observations_and_refs() -> None:
    ctx = context(RoutingStatus.PERSONALIZED_EXPERIMENT_READY)
    performance = ctx.performance_evidence[0]
    association = ctx.association_evidence[0]
    decision = output(ctx, DecisionStatus.PERSONALIZED_EXPERIMENT).model_copy(update={
        "observations": (
            PerformanceObservation(
                claim_type="performance_comparison",
                evidence_ref=evidence_ref(performance.ref), metric=performance.metric,
                horizon=performance.horizon, comparison="target_vs_historical_median",
                direction="above",
            ),
            AssociationObservation(
                claim_type="descriptive_association",
                evidence_ref=evidence_ref(association.ref), feature=association.feature,
                metric=association.metric, horizon=association.horizon,
                direction="positive", descriptive_only=True,
            ),
        ),
    })
    result = present(
        decision_id=uuid4(), social_account_id=uuid4(), available_at=NOW,
        output=decision, disposition=None,
    )
    assert result.evidence[0].artifact_id == performance.ref.id
    assert result.evidence[0].metric == performance.metric.value
    assert result.evidence[0].horizon == performance.horizon.value
    assert "validated historical comparison" in result.evidence[0].description
    assert result.evidence[1].artifact_id == association.ref.id
    assert "descriptive, non-causal" in result.evidence[1].description
    assert "120" not in result.evidence[0].description


def test_all_uncertainties_are_visible() -> None:
    ctx = context(RoutingStatus.WEAK_EVIDENCE_EXPERIMENT)
    decision = output(ctx, DecisionStatus.WEAK_EVIDENCE_EXPERIMENT).model_copy(
        update={
            "uncertainties": (
                Uncertainty(kind=UncertaintyKind.LIMITED_EVIDENCE),
                Uncertainty(kind=UncertaintyKind.OMITTED_CONTEXT),
            )
        }
    )
    result = present(
        decision_id=uuid4(),
        social_account_id=uuid4(),
        available_at=NOW,
        output=decision,
        disposition="rejected",
    )
    assert len(result.uncertainties) == 2
    assert not result.can_accept and result.outcome is None


def test_accepted_progress_distinguishes_plan_publication_maturity_and_evaluation() -> None:
    ctx = context(RoutingStatus.WEAK_EVIDENCE_EXPERIMENT)
    decision = output(ctx, DecisionStatus.WEAK_EVIDENCE_EXPERIMENT)

    def accepted(
        execution: bool = False,
        trials: tuple[TrialDisplayV1, ...] = (),
        deviation: str | None = None,
    ):
        return present(
            decision_id=uuid4(), social_account_id=uuid4(), available_at=NOW,
            output=decision, disposition="accepted", as_of=NOW,
            execution_id=uuid4() if execution else None,
            trials=trials, deviation_status=deviation,
        )

    no_plan = accepted()
    assert no_plan.outcome is not None
    assert no_plan.outcome.lifecycle_status == OutcomeStatus.PENDING_EXECUTION
    plan_trials = tuple(
        TrialDisplayV1(
            trial_number=number,
            condition="control" if number % 2 else "treatment",
            presence="absent" if number % 2 else "present",
        )
        for number in range(1, 5)
    )
    plan = accepted(True, plan_trials)
    assert plan.outcome is not None
    assert plan.outcome.lifecycle_status == OutcomeStatus.PENDING_PUBLICATION
    published = tuple(
        trial.model_copy(update={
            "content_item_id": uuid4(),
            "published_at": NOW - timedelta(hours=1),
        })
        for trial in plan_trials
    )
    maturing = accepted(True, published)
    assert maturing.outcome is not None
    assert maturing.outcome.lifecycle_status == OutcomeStatus.PENDING_MATURITY
    mature_trials = tuple(
        trial.model_copy(update={"published_at": NOW - timedelta(days=2)})
        for trial in published
    )
    mature = accepted(True, mature_trials)
    assert mature.outcome is not None
    assert mature.outcome.lifecycle_status == "evaluation_pending"
    deviated = accepted(True, published, "deviated")
    assert deviated.outcome is not None
    assert deviated.outcome.lifecycle_status == OutcomeStatus.NOT_EVALUABLE
    assert "deviated" in deviated.outcome.message


@pytest.mark.parametrize(
    "status",
    [
        OutcomeStatus.PARTIALLY_EVALUATED,
        OutcomeStatus.NOT_EVALUABLE,
        OutcomeStatus.MISSING_OBSERVATION,
        OutcomeStatus.EVALUATED,
    ],
)
def test_canonical_outcome_status_is_preserved(status: OutcomeStatus) -> None:
    ctx = context(RoutingStatus.WEAK_EVIDENCE_EXPERIMENT)
    evaluation = DecisionOutcomeEvaluation(
        evaluation_id=uuid4(),
        decision_id=uuid4(),
        execution_id=uuid4(),
        evaluation_at=NOW,
        available_at=NOW,
        lifecycle_status=status,
        trial_outcomes=(),
        control_median=Decimal("0") if status == OutcomeStatus.EVALUATED else None,
        treatment_median=Decimal("2") if status == OutcomeStatus.EVALUATED else None,
        difference=Decimal("2") if status == OutcomeStatus.EVALUATED else None,
        ratio=None,
        direction=Direction.TREATMENT_HIGHER
        if status == OutcomeStatus.EVALUATED
        else Direction.UNAVAILABLE,
        fingerprint=None,
    )
    result = present(
        decision_id=uuid4(),
        social_account_id=uuid4(),
        available_at=NOW,
        output=output(ctx, DecisionStatus.WEAK_EVIDENCE_EXPERIMENT),
        disposition="accepted",
        execution_id=uuid4(),
        evaluation=evaluation,
    )
    assert result.outcome is not None
    assert result.outcome.lifecycle_status == status
    assert result.outcome.descriptive_only
    if status == OutcomeStatus.EVALUATED:
        assert result.outcome.ratio is None
        assert result.outcome.difference == Decimal("2")
        assert '"difference":"2"' in result.model_dump_json()
        assert '"ratio":null' in result.model_dump_json()
        assert "observed" in result.outcome.message.lower()
        assert "observed" in (result.outcome.direction_label or "").lower()
    else:
        assert result.outcome.direction_label is None


def test_forbidden_claims_are_absent_from_all_templates() -> None:
    import app.decision.presentation as copy

    strings = (
        list(copy.STATUS_LABEL.values())
        + list(copy.UNCERTAINTY_COPY.values())
        + list(copy.ABSTENTION_COPY.values())
        + list(copy.IDEA_COPY.values())
        + list(copy.LIFECYCLE_COPY.values())
        + list(copy.DIRECTION_COPY.values())
        + list(copy.PROTOCOL_COPY.values())
    )
    strings.append(copy.EVALUATION_PENDING_COPY)
    strings.extend(view(status).model_dump_json() for status in DecisionStatus)
    full = " ".join(strings).lower()
    for forbidden in (
        "will increase", "caused", "proven", "guaranteed", "your audience prefers",
        "experiment failed", "recommendation was wrong", "recommendation worked",
        "strategy succeeded", "ai improved",
    ):
        assert forbidden not in full


@pytest.mark.parametrize("protocol", list(ProtocolStatus))
def test_equal_completed_outcome_has_no_winner_and_preserves_protocol(
    protocol: ProtocolStatus,
) -> None:
    ctx = context(RoutingStatus.WEAK_EVIDENCE_EXPERIMENT)
    evaluation = DecisionOutcomeEvaluation(
        evaluation_id=uuid4(), decision_id=uuid4(), execution_id=uuid4(),
        evaluation_at=NOW, available_at=NOW, lifecycle_status=OutcomeStatus.EVALUATED,
        trial_outcomes=(), control_median=Decimal("5"), treatment_median=Decimal("5"),
        difference=Decimal("0"), ratio=Decimal("1"), direction=Direction.EQUAL,
        fingerprint=None,
    )
    result = present(
        decision_id=uuid4(), social_account_id=uuid4(), available_at=NOW,
        output=output(ctx, DecisionStatus.WEAK_EVIDENCE_EXPERIMENT),
        disposition="accepted", execution_id=uuid4(), evaluation=evaluation,
        protocol_status=ProtocolStatus.ON_PROTOCOL,
        deviation_status=protocol if protocol != ProtocolStatus.ON_PROTOCOL else None,
    )
    assert result.outcome is not None
    assert result.outcome.lifecycle_status == OutcomeStatus.EVALUATED
    assert result.outcome.evaluation_id == evaluation.evaluation_id
    assert result.outcome.direction_label == "The observed medians were equal."
    assert result.execution_protocol is not None
    assert result.execution_protocol.status == protocol
    wire = result.model_dump(mode="json")
    assert wire["execution_protocol"]["status"] == protocol.value
    assert wire["outcome"]["lifecycle_status"] == "evaluated"


def test_linked_display_metadata_is_additive_deterministic_and_semantically_inert() -> None:
    ctx = context(RoutingStatus.WEAK_EVIDENCE_EXPERIMENT)
    decision = output(ctx, DecisionStatus.WEAK_EVIDENCE_EXPERIMENT)
    trial = TrialDisplayV1(
        trial_number=1, condition="control", presence="absent",
        content_item_id=uuid4(), published_at=NOW - timedelta(hours=1),
    )
    decision_id, execution_id = uuid4(), uuid4()

    def project(item: TrialDisplayV1):
        return present(
            decision_id=decision_id, social_account_id=ctx.creator_scope.social_account_id,
            available_at=NOW, output=decision, disposition="accepted",
            execution_id=execution_id, trials=(item,), as_of=NOW,
        )

    original = project(trial)
    display_trial = trial.model_copy(update={"platform": "instagram", "caption": "My post"})
    display = project(display_trial)
    assert display == project(display_trial)
    assert display.trials[0].platform == "instagram"
    assert display.trials[0].caption == "My post"
    assert display.trials[0].content_item_id == original.trials[0].content_item_id
    assert display.trials[0].published_at == original.trials[0].published_at
    assert display.trials[0].condition == "control"
    assert display.canonical_status == DecisionStatus.WEAK_EVIDENCE_EXPERIMENT
    assert display.outcome == original.outcome
    assert display.evidence == original.evidence
    assert display.experiment == original.experiment
    assert display.model_dump(exclude={"trials"}) == original.model_dump(exclude={"trials"})
