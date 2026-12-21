from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from app.analytics.creator_profile_baselines import CreatorProfileBaseline
from app.analytics.strategic_signals import (
    StrategicSignalBand,
    StrategicSignalBuilder,
    StrategicSignalCode,
)

PROFILE_ID = UUID("11111111-1111-1111-1111-111111111111")
CREATOR_ID = UUID("22222222-2222-2222-2222-222222222222")
NOW = datetime(2026, 9, 12, tzinfo=UTC)


def test_strategic_signals_are_factual_ordered_and_reproducible() -> None:
    profile = baseline(
        content_understanding=understanding(
            owned=10,
            feature_count=8,
            considered=10,
            transcript_ratio="0.5",
            visual_ratio="0.2",
            token_median="148",
            line_median="12",
            observation_median="2",
            kind_median="1",
        ),
        outcome_learning_count=5,
    )

    first = StrategicSignalBuilder().build(profile)
    second = StrategicSignalBuilder().build(profile)

    assert first == second
    assert [item.code for item in first] == [
        StrategicSignalCode.FEATURE_BASELINE_COVERAGE,
        StrategicSignalCode.TRANSCRIPT_EVIDENCE_COVERAGE,
        StrategicSignalCode.VISUAL_EVIDENCE_COVERAGE,
        StrategicSignalCode.MEDIAN_TRANSCRIPT_TOKEN_COUNT,
        StrategicSignalCode.MEDIAN_TRANSCRIPT_LINE_COUNT,
        StrategicSignalCode.MEDIAN_VISUAL_OBSERVATION_COUNT,
        StrategicSignalCode.MEDIAN_VISUAL_OBSERVATION_KIND_COUNT,
        StrategicSignalCode.OUTCOME_LEARNING_AVAILABILITY,
    ]
    assert [(item.value, item.reference_count, item.band) for item in first[:3]] == [
        (Decimal("0.8"), 10, StrategicSignalBand.STRONG),
        (Decimal("0.5"), 10, StrategicSignalBand.MODERATE),
        (Decimal("0.2"), 10, StrategicSignalBand.SPARSE),
    ]
    assert [(item.value, item.band) for item in first[3:]] == [
        (Decimal("148"), None),
        (Decimal("12"), None),
        (Decimal("2"), None),
        (Decimal("1"), None),
        (Decimal("5"), StrategicSignalBand.MODERATE),
    ]
    assert all(
        item.source_profile_id == PROFILE_ID and item.source_profile_version == 3 for item in first
    )


@pytest.mark.parametrize(
    ("ratio", "expected"),
    [
        (None, StrategicSignalBand.NO_EVIDENCE),
        ("0", StrategicSignalBand.SPARSE),
        ("0.499", StrategicSignalBand.SPARSE),
        ("0.5", StrategicSignalBand.MODERATE),
        ("0.799", StrategicSignalBand.MODERATE),
        ("0.8", StrategicSignalBand.STRONG),
    ],
)
def test_coverage_signal_bands_apply_documented_boundaries(
    ratio: str | None, expected: StrategicSignalBand
) -> None:
    signals = StrategicSignalBuilder().build(
        baseline(
            content_understanding=understanding(
                owned=0,
                feature_count=0,
                considered=0 if ratio is None else 10,
                transcript_ratio=ratio,
                visual_ratio=ratio,
            )
        )
    )

    assert [signal.band for signal in signals[:3]] == [
        StrategicSignalBand.NO_EVIDENCE,
        expected,
        expected,
    ]


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        (0, StrategicSignalBand.NO_EVIDENCE),
        (1, StrategicSignalBand.SPARSE),
        (4, StrategicSignalBand.SPARSE),
        (5, StrategicSignalBand.MODERATE),
        (9, StrategicSignalBand.MODERATE),
        (10, StrategicSignalBand.STRONG),
    ],
)
def test_outcome_learning_signal_bands_apply_documented_boundaries(
    count: int, expected: StrategicSignalBand
) -> None:
    signals = StrategicSignalBuilder().build(baseline(outcome_learning_count=count))

    assert len(signals) == 1
    assert signals[0].code == StrategicSignalCode.OUTCOME_LEARNING_AVAILABILITY
    assert signals[0].band == expected
    assert signals[0].value == Decimal(count)


def test_empty_or_unsupported_profile_evidence_produces_no_signals() -> None:
    assert StrategicSignalBuilder().build(baseline()) == ()
    assert (
        StrategicSignalBuilder().build(
            baseline(evidence={"transcript_evidence": {"included_transcript_count": 99}})
        )
        == ()
    )


def baseline(
    *,
    content_understanding: dict[str, object] | None = None,
    outcome_learning_count: int | None = None,
    evidence: dict[str, object] | None = None,
) -> CreatorProfileBaseline:
    payload = {} if evidence is None else evidence
    if content_understanding is not None:
        payload["content_understanding_evidence"] = content_understanding
    if outcome_learning_count is not None:
        payload["outcome_learning_evidence"] = {"total_count": outcome_learning_count}
    return CreatorProfileBaseline(
        id=PROFILE_ID,
        creator_id=CREATOR_ID,
        version=3,
        schema_version="6",
        evidence=payload,
        created_at=NOW,
    )


def understanding(
    *,
    owned: int,
    feature_count: int,
    considered: int,
    transcript_ratio: str | None,
    visual_ratio: str | None,
    token_median: str | None = None,
    line_median: str | None = None,
    observation_median: str | None = None,
    kind_median: str | None = None,
) -> dict[str, object]:
    return {
        "creator_owned_content_item_count": owned,
        "content_items_with_feature_baseline_count": feature_count,
        "content_items_considered_count": considered,
        "transcript_evidence_content_ratio": transcript_ratio,
        "visual_evidence_content_ratio": visual_ratio,
        "median_transcript_whitespace_delimited_token_count_total": token_median,
        "median_transcript_line_count_total": line_median,
        "median_visual_observation_count": observation_median,
        "median_visual_observation_kind_count": kind_median,
    }
