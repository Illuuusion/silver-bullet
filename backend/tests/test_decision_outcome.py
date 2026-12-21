"""The deterministic comparison makes descriptive measurements only."""

from datetime import UTC, datetime
from decimal import Decimal, localcontext
from uuid import uuid4

from app.analytics.metric_horizons import MetricHorizon
from app.decision.outcome import (
    Direction,
    TrialCondition,
    TrialOutcome,
    comparison,
    plan_conditions,
)


def _trial(condition: TrialCondition, value: str) -> TrialOutcome:
    now = datetime.now(UTC)
    return TrialOutcome(
        trial_id=uuid4(),
        trial_number=1,
        content_id=uuid4(),
        published_at=now,
        condition=condition,
        metric="views",
        horizon=MetricHorizon.HOURS_24,
        snapshot_id=uuid4(),
        observed_value=Decimal(value),
        observed_at=now,
        effective_available_at=now,
    )


def test_allocation_alternates_and_gives_control_one_extra_odd_trial() -> None:
    assert plan_conditions(4) == (
        TrialCondition.CONTROL,
        TrialCondition.TREATMENT,
        TrialCondition.CONTROL,
        TrialCondition.TREATMENT,
    )
    assert plan_conditions(3) == plan_conditions(4)[:3]


def test_decimal_comparison_zero_equal_and_both_directions() -> None:
    zero = comparison(
        (_trial(TrialCondition.CONTROL, "0"), _trial(TrialCondition.TREATMENT, "1.25"))
    )
    assert zero == (
        Decimal("0"),
        Decimal("1.25"),
        Decimal("1.25"),
        None,
        Direction.TREATMENT_HIGHER,
    )
    equal = comparison(
        (_trial(TrialCondition.CONTROL, "1.25"), _trial(TrialCondition.TREATMENT, "1.25"))
    )
    assert equal[-1] == Direction.EQUAL
    lower = comparison(
        (_trial(TrialCondition.CONTROL, "3"), _trial(TrialCondition.TREATMENT, "1.5"))
    )
    assert lower[2:] == (Decimal("-1.5"), Decimal("0.5"), Direction.CONTROL_HIGHER)


def test_ratio_is_independent_of_ambient_decimal_precision() -> None:
    trials = (_trial(TrialCondition.CONTROL, "3"), _trial(TrialCondition.TREATMENT, "1"))
    expected = comparison(trials)
    with localcontext() as context:
        context.prec = 5
        assert comparison(trials) == expected
