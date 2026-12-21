"""Hand-checkable Stage 11 arithmetic and identity policy."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from uuid import UUID

import pytest

from app.analytics.content_performance_associations import (
    AssociationAnalysisDefinitionV1,
    AssociationObservation,
    SemanticFeature,
    association_fingerprint,
    cohort_fingerprint,
    ordered_observations,
    summarize_groups,
)
from app.content.models import ContentSemanticAnnotation
from app.content.semantic_annotations import SemanticProducer
from app.infrastructure.persistence.content_performance_associations import (
    _feature_value,  # pyright: ignore[reportPrivateUsage]
)


def observations(groups: list[tuple[str, str]]) -> tuple[AssociationObservation, ...]:
    return ordered_observations(
        [
            AssociationObservation(
                UUID(int=index + 1),
                datetime(2026, 9, 1, tzinfo=UTC) + timedelta(days=index),
                UUID(int=100 + index),
                UUID(int=200 + index),
                UUID(int=300 + index),
                feature,
                Decimal(value),
            )
            for index, (feature, value) in enumerate(groups)
        ]
    )


@pytest.mark.parametrize(
    "feature", [SemanticFeature.HOOK_PRESENT, SemanticFeature.CALL_TO_ACTION_PRESENT]
)
def test_binary_groups_are_descriptive_and_exact(feature: SemanticFeature) -> None:
    members = observations(
        [("false", value) for value in ("0.8", "0.9", "1.0", "1.1", "1.2")]
        + [("true", value) for value in ("1.0", "1.1", "1.2", "1.3", "1.4")]
    )
    summary, sparse = summarize_groups(feature, members)
    assert sparse == 0
    assert summary == {
        "groups": [
            {"value": "false", "count": 5, "median": "1.0"},
            {"value": "true", "count": 5, "median": "1.2"},
        ],
        "median_difference": "0.2",
        "median_ratio": "1.200000000000",
    }


def test_topic_groups_are_lexical_and_sparse_members_remain_in_cohort() -> None:
    members = observations([("zeta", "1.0")] * 5 + [("alpha", "2.0")] * 5 + [("sparse", "9.0")] * 2)
    summary, sparse = summarize_groups(SemanticFeature.PRIMARY_TOPIC, members)
    assert sparse == 2
    assert summary == {
        "groups": [
            {"value": "alpha", "count": 5, "median": "2.0"},
            {"value": "zeta", "count": 5, "median": "1.0"},
        ]
    }


def test_minimum_group_and_zero_denominator() -> None:
    with pytest.raises(ValueError, match="insufficient_group_size"):
        summarize_groups(
            SemanticFeature.HOOK_PRESENT, observations([("false", "1")] * 4 + [("true", "2")] * 10)
        )
    summary, _ = summarize_groups(
        SemanticFeature.HOOK_PRESENT, observations([("false", "0")] * 5 + [("true", "2")] * 5)
    )
    assert summary["median_ratio"] is None
    assert summary["median_difference"] == "2"


def test_even_group_medians_do_not_depend_on_ambient_decimal_precision() -> None:
    members = observations(
        [("false", value) for value in ("1.000000000001",) * 3 + ("1.000000000003",) * 3]
        + [("true", value) for value in ("1.000000000005",) * 3 + ("1.000000000007",) * 3]
    )
    with localcontext() as context:
        context.prec = 8
        summary, _ = summarize_groups(SemanticFeature.HOOK_PRESENT, members)
    assert summary["groups"] == [
        {"value": "false", "count": 6, "median": "1.000000000002"},
        {"value": "true", "count": 6, "median": "1.000000000006"},
    ]
    assert summary["median_difference"] == "0.000000000004"


def test_unsupported_semantics_are_not_false_or_a_topic() -> None:
    annotation = ContentSemanticAnnotation(
        status="completed",
        payload={
            "content_summary": None,
            "primary_topic": None,
            "hook": {"present": False, "description": None, "evidence_refs": []},
            "call_to_action": {"present": False, "description": None, "evidence_refs": []},
        },
    )
    assert _feature_value(annotation, SemanticFeature.HOOK_PRESENT) == "false"
    assert _feature_value(annotation, SemanticFeature.PRIMARY_TOPIC) is None
    annotation.status = "insufficient_evidence"
    assert _feature_value(annotation, SemanticFeature.HOOK_PRESENT) is None


def test_exact_cohort_identity_changes_with_an_exact_source_or_value() -> None:
    members = observations([("false", "1")] * 5 + [("true", "2")] * 5)
    definition = AssociationAnalysisDefinitionV1(
        creator_id=UUID(int=1),
        social_account_id=UUID(int=2),
        provider="instagram",
        content_kind="short_video",
        semantic_producer=SemanticProducer("ollama", "model@digest", "runtime", "config"),
        feature=SemanticFeature.HOOK_PRESENT,
        metric_name="views",
        metric_unit="count",
        horizon="24h",
        analysis_cutoff_published_at=datetime(2026, 10, 1, tzinfo=UTC),
    )
    original = association_fingerprint(definition, members, 10, 0, 0)
    assert original == association_fingerprint(definition, members, 10, 0, 0)
    changed = list(members)
    changed[-1] = AssociationObservation(
        changed[-1].content_item_id,
        changed[-1].published_at,
        changed[-1].representation_id,
        changed[-1].annotation_id,
        UUID(int=999),
        changed[-1].feature_value,
        changed[-1].performance_value,
    )
    assert cohort_fingerprint(members) != cohort_fingerprint(tuple(changed))
    assert original != association_fingerprint(definition, tuple(changed), 10, 0, 0)
