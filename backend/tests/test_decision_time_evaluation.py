"""Hand-checkable publication-time leakage and chronological evaluation cases."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from app.analytics.decision_time_evaluation import (
    Item,
    MissingReason,
    Observation,
    as_of_baseline,
    chronological_splits,
    matured_label,
    rolling_training_windows,
)
from app.analytics.metric_horizons import MetricHorizon
from app.content.semantic_evaluation import (
    HumanLabel,
    SemanticPrediction,
    evaluate_binary,
    topic_fragmentation,
)

START = datetime(2026, 1, 1, tzinfo=UTC)
ACCOUNT = UUID(int=1)


def item(index: int, at: datetime | None = None, sha: str | None = None) -> Item:
    return Item(
        UUID(int=100 + index),
        ACCOUNT,
        "instagram",
        "short_video",
        at if at is not None else START + timedelta(days=index),
        sha,
    )


def observation(
    index: int, value: int, available: datetime | None, *, observed: datetime | None = None
) -> Observation:
    published = START + timedelta(days=index)
    return Observation(
        UUID(int=1000 + index),
        item(index).id,
        "views",
        Decimal(value),
        observed or published + timedelta(hours=24),
        available,
    )


def test_future_horizon_is_excluded_even_for_earlier_post() -> None:
    target = item(1, START + timedelta(hours=12))
    historical = item(0)
    result = as_of_baseline(
        target=target,
        history=(historical, target),
        observations=(observation(0, 10, START + timedelta(days=1)),),
        metric_name="views",
        horizon=MetricHorizon.HOURS_24,
    )
    assert result.members == ()
    assert result.reason == MissingReason.HISTORICAL_OBSERVATION_NOT_AVAILABLE


def test_available_history_unknown_availability_and_exact_boundary() -> None:
    target = item(10)
    rows = tuple(
        observation(
            i,
            (i + 1) * 10,
            target.published_at
            if i == 4
            else None
            if i == 3
            else START + timedelta(days=i, hours=25),
        )
        for i in range(5)
    )
    result = as_of_baseline(
        target=target,
        history=tuple(item(i) for i in range(5)),
        observations=rows,
        metric_name="views",
        horizon=MetricHorizon.HOURS_24,
    )
    assert {member.item.id for member in result.members} == {item(i).id for i in (0, 1, 2, 4)}
    assert result.excluded_unknown_availability == 1
    assert result.reason == MissingReason.UNKNOWN_LEGACY_AVAILABILITY


def test_future_content_and_target_never_enter_baseline() -> None:
    target = item(10)
    earlier = tuple(item(i) for i in range(5))
    future = item(11)
    rows = tuple(observation(i, 10 + i, START + timedelta(days=i, hours=25)) for i in range(5)) + (
        observation(11, 999, target.published_at),
        observation(10, 888, target.published_at),
    )
    baseline = as_of_baseline(
        target=target,
        history=earlier + (future, target),
        observations=rows,
        metric_name="views",
        horizon=MetricHorizon.HOURS_24,
    )
    assert baseline.reason is None
    assert {member.item.id for member in baseline.members} == {row.id for row in earlier}


def test_recent_median_error_and_fixed_decision_time() -> None:
    target = item(20)
    history = tuple(item(i) for i in range(10))
    rows = tuple(
        observation(i, (i + 1) * 10, START + timedelta(days=i, hours=25)) for i in range(10)
    )
    before = as_of_baseline(
        target=target,
        history=history,
        observations=rows,
        metric_name="views",
        horizon=MetricHorizon.HOURS_24,
    )
    assert target.published_at is not None
    later = observation(
        9,
        999,
        target.published_at + timedelta(days=1),
        observed=START + timedelta(days=9, hours=25),
    )
    # A later observation cannot change an already fixed as-of membership.
    after = as_of_baseline(
        target=target,
        history=history,
        observations=rows + (later,),
        metric_name="views",
        horizon=MetricHorizon.HOURS_24,
    )
    assert before.median_value == Decimal(55)
    assert before.fingerprint == after.fingerprint
    assert before.median_value is not None
    assert abs(Decimal(80) - before.median_value) == Decimal(25)


def test_unavailable_baseline_remains_fixed_at_same_cutoff() -> None:
    target = item(10)
    cutoff = START + timedelta(days=11)
    history = tuple(item(i) for i in range(4))
    rows = tuple(observation(i, 10, START + timedelta(days=i, hours=25)) for i in range(4))
    first = as_of_baseline(
        target=target,
        history=history,
        observations=rows,
        metric_name="views",
        horizon=MetricHorizon.HOURS_24,
        observation_cutoff=cutoff,
    )
    late = Observation(
        UUID(int=9999),
        item(3).id,
        "views",
        Decimal(100),
        START + timedelta(days=3, hours=24),
        cutoff + timedelta(days=1),
        cutoff + timedelta(days=1),
    )
    rebuilt = as_of_baseline(
        target=target,
        history=history,
        observations=rows + (late,),
        metric_name="views",
        horizon=MetricHorizon.HOURS_24,
        observation_cutoff=cutoff,
    )
    assert first.reason == MissingReason.HISTORICAL_BASELINE_INSUFFICIENT
    assert first.fingerprint == rebuilt.fingerprint


def test_20_post_missingness_and_maturity() -> None:
    posts = tuple(item(i) for i in range(20))
    cutoff = START + timedelta(days=21)
    rows = tuple(
        observation(i, 10 + i, None if i in (2, 3) else START + timedelta(days=i, hours=25))
        for i in range(20)
        if i not in (5, 6, 7)
    )
    labels = [
        matured_label(target=post, observations=rows, evaluation_cutoff=cutoff) for post in posts
    ]
    assert sum(label is not None for label, _ in labels) == 15
    assert sum(reason == MissingReason.MISSING_METRIC for _, reason in labels) == 3
    assert sum(reason == MissingReason.UNKNOWN_LEGACY_AVAILABILITY for _, reason in labels) == 2
    baselines = [
        as_of_baseline(
            target=post,
            history=posts,
            observations=rows,
            metric_name="views",
            horizon=MetricHorizon.HOURS_24,
            observation_cutoff=cutoff,
        )
        for post in posts
    ]
    semantic_available = {post.id for post in posts[10:15]}
    # Post 9's 24h observation arrives after post 10's decision instant.
    assert sum(result.reason is None for result in baselines) == 9
    assert len(semantic_available) == 5
    assert (
        sum(
            label is not None and baseline.reason is None and post.id in semantic_available
            for post, (label, _), baseline in zip(posts, labels, baselines, strict=True)
        )
        == 4
    )


def test_chronological_split_keeps_exact_sha_together() -> None:
    posts = tuple(item(i, sha="a" * 64 if i in (0, 19) else None) for i in range(20))
    split = chronological_splits(posts)
    assert item(0).id not in split
    assert split[item(19).id] == "test"
    assert split[item(7).id] == "validation"
    assert split[item(15).id] == "test"
    windows = rolling_training_windows(posts, frozenset(split))
    assert item(19).id not in windows[item(7).id]
    assert item(0).id not in windows[item(19).id]
    assert item(7).id in windows[item(19).id]


def test_human_binary_evaluation_and_producer_separation() -> None:
    labels = (
        HumanLabel(item(0).id, "hook.present", "true", "reviewer-1"),
        HumanLabel(item(1).id, "hook.present", "false", "reviewer-1"),
    )
    producer_a = ("ollama", "model-a", "runtime", "config", 1, 1)
    producer_b = ("ollama", "model-b", "runtime", "config", 1, 1)
    predictions = (
        SemanticPrediction(item(0).id, producer_a, True, None, "Cooking"),
        SemanticPrediction(item(1).id, producer_a, True, None, "cooking"),
        SemanticPrediction(item(2).id, producer_a, False, None, " Cooking "),
        SemanticPrediction(item(0).id, producer_b, False, None, "Food"),
    )
    results = evaluate_binary(labels, predictions)
    hook_a = next(
        row for row in results if row.producer == producer_a and row.field == "hook.present"
    )
    assert (
        hook_a.covered_count,
        hook_a.disagreement_count,
        hook_a.accuracy,
        hook_a.precision,
        hook_a.recall,
    ) == (2, 1, 0.5, 0.5, 1.0)
    topics = topic_fragmentation(predictions)
    topic_a = next(row for row in topics if row.producer == producer_a)
    assert (topic_a.unique_topic_count, topic_a.singleton_count) == (3, 3)
