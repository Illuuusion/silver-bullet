"""Deterministic owned-source selection; observations never establish creative causality."""

import re
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

from app.analytics.comparable_measurements import (
    DerivedComparableMetric,
    build_metric_horizon_measurements,
)
from app.analytics.comparable_performance import (
    MINIMUM_POPULATION,
    PerformanceValue,
    ordered_members,
    summarize,
)
from app.analytics.metric_horizons import MetricHorizon, MetricSnapshotObservation
from app.creator_studio.evidence import evidence_projection

POLICY = "studio-owned-relevant-7d-v1"
# Function words cannot make an unrelated Reel relevant. Prefixes cover common
# inflections without a model, downloads or an inferred author profile.
STOP_WORDS = frozenset(
    [
        "the",
        "and",
        "with",
        "this",
        "that",
        "from",
        "into",
        "about",
        "show",
        "film",
        "video",
        "reel",
        "reels",
        "want",
        "how",
        "for",
        "your",
        "you",
        "one",
        "only",
        "seconds",
        "camera",
        "phone",
        "window",
        "before",
        "after",
        "using",
        "make",
        "как",
        "что",
        "это",
        "для",
        "про",
        "хочу",
        "снять",
        "видео",
        "рилс",
        "reels",
        "минут",
        "секунд",
        "камера",
        "телефон",
        "окна",
        "окно",
        "перед",
        "после",
        "только",
        "один",
        "одна",
        "меня",
        "мой",
        "моя",
        "мои",
        "свои",
        "без",
        "при",
        "или",
        "and",
        "then",
        "have",
        "has",
        "will",
        "can",
        "not",
        "our",
        "его",
        "она",
        "они",
        "мне",
        "мне",
        "это",
        "так",
        "где",
        "чтобы",
    ]
)


def terms(value: str) -> set[str]:
    return {
        word[:4]
        for word in re.findall(r"[^\W\d_]+", value.casefold())
        if len(word) >= 3 and word not in STOP_WORDS
    }


def relevance(note: str, source: dict[str, Any]) -> int:
    # Match exactly the text inference can see, never metrics, IDs or JSON keys.
    projected = evidence_projection({"sources": [source]})[0]
    text = " ".join(projected[field] for field in ("caption", "transcript", "ocr"))
    return len(terms(note) & terms(text))


def performance_context(
    publications: Mapping[UUID, datetime | None],
    observations: list[MetricSnapshotObservation],
) -> dict[str, dict[str, Any]]:
    """Reuse analytics' 7d/+12h, shared-event ratios and five-member minimum.

    The baseline is all eligible stored Reels in this account, not the chosen five
    profiles. Save/share rates use reach, not guessed followers or retention.
    """
    by_content: dict[UUID, list[MetricSnapshotObservation]] = defaultdict(list)
    for observation in observations:
        if observation.metric_value.is_finite() and observation.metric_value >= 0:
            by_content[observation.content_item_id].append(observation)
    populations: dict[str, list[PerformanceValue]] = defaultdict(list)
    for content_id, published_at in publications.items():
        if published_at is None:
            continue
        measurement = build_metric_horizon_measurements(
            content_item_id=content_id,
            published_at=published_at,
            duration_seconds=None,
            horizon=MetricHorizon.DAYS_7,
            observations=tuple(by_content[content_id]),
        )
        for metric in (DerivedComparableMetric.SAVE_RATE, DerivedComparableMetric.SHARE_RATE):
            rate = measurement.derived_value(metric)
            if rate.value is not None:
                populations[metric.value].append(
                    PerformanceValue(content_id, published_at, rate.value, rate.source_values)
                )
        for raw in measurement.raw_values:
            if raw.metric_name == "views":
                populations["views"].append(
                    PerformanceValue(content_id, published_at, raw.metric_value, (raw,))
                )
    result: dict[str, dict[str, Any]] = {}
    for name, values in populations.items():
        members = ordered_members(values)
        for value in values:
            fact: dict[str, Any] = {
                "metric": name,
                "value": str(value.value),
                "observed_at": value.observed_at.isoformat(),
                "snapshot_ids": [str(source.selected_snapshot_id) for source in value.sources],
                "cohort_size": len(members),
                "median": None,
                "percentile_rank": None,
                "above_median": None,
            }
            if len(members) >= MINIMUM_POPULATION:
                summary = summarize(value.value, members)
                fact.update(
                    median=str(summary.median),
                    percentile_rank=str(summary.percentile_rank),
                    above_median=value.value > summary.median,
                )
            entry = result.setdefault(
                str(value.content_item_id),
                {
                    "horizon": "7d_to_7d12h_earliest_observation",
                    "scope": "stored_reels_same_account",
                    "policy": POLICY,
                    "metrics": [],
                    "limitation": "Descriptive association only; no cause of success or preference",
                },
            )
            entry["metrics"].append(fact)
    return result


def selection_key(
    source: dict[str, Any], note: str, previous: set[str]
) -> tuple[bool, int, Decimal]:
    performance = cast(dict[str, Any], source.get("comparable_performance") or {})
    facts: list[dict[str, Any]] = performance.get("metrics", [])
    # Normalized save/share outcomes help choose among equally relevant sources.
    # Missing rates do not become zero; views alone never imply an effective style.
    rates = [
        Decimal(fact["percentile_rank"])
        for fact in facts
        if fact["metric"] in {"save_rate", "share_rate"} and fact.get("percentile_rank") is not None
    ]
    return (
        source["content_id"] in previous,
        relevance(note, source),
        sum(rates, Decimal(0)) / len(rates) if rates else Decimal("-1"),
    )
