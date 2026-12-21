"""Closed Stage 12A contract and descriptive contradiction policy."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.analytics.comparable_measurements import ComparableRawMetric
from app.analytics.metric_horizons import MetricHorizon
from app.decision.context import (
    AssociationEvidence,
    AssociationGroup,
    ContentMissingReason,
    CoverageEvidence,
    CreatorScope,
    EvidenceKind,
    EvidenceQualitySummary,
    EvidenceRef,
    RecentContent,
    RoutingStatus,
    SelectionLimit,
    SemanticProducerIdentity,
    SemanticValidationStatus,
    SourceIdentity,
    SourceKind,
    SuccessMeasure,
    contradictory_association_directions,
    contradictory_direction_summaries,
    order_recent_content,
    seal_context,
)


def _association(difference: str) -> AssociationEvidence:
    return AssociationEvidence(
        ref=EvidenceRef(kind=EvidenceKind.ASSOCIATION_EVIDENCE, id=uuid4()),
        schema_version=1,
        association_policy_version=1,
        performance_schema_version=1,
        horizon_policy_version=1,
        comparison_policy_version=1,
        metric_formula_version=1,
        feature="hook.present",
        metric=ComparableRawMetric.VIEWS,
        unit="count",
        horizon=MetricHorizon.HOURS_24,
        eligible_count=10,
        candidate_count=10,
        groups=(
            AssociationGroup(value="false", count=5, median="1.0"),
            AssociationGroup(
                value="true", count=5, median="0.8" if difference.startswith("-") else "1.5"
            ),
        ),
        median_difference=difference,
        median_ratio=None,
        sparse_group_count=0,
        excluded_missing_feature=0,
        excluded_missing_performance=0,
        producer=SemanticProducerIdentity(
            provider="fixture",
            model="fixture",
            runtime_version="1",
            config_version="1",
            prompt_template_version=1,
            annotation_schema_version=1,
        ),
        analysis_cutoff_published_at=datetime(2026, 8, 1, tzinfo=UTC),
        available_at=datetime(2026, 9, 1, tzinfo=UTC),
    )


def test_conflicting_descriptive_directions_are_reported() -> None:
    positive, negative = _association("0.5"), _association("-0.2")
    assert contradictory_association_directions((positive, negative))
    assert not contradictory_association_directions((positive, _association("0.1")))
    assert contradictory_direction_summaries(
        (
            ("hook.present", "views", "24h", "0.5"),
            ("hook.present", "views", "24h", "0.1"),
            ("hook.present", "views", "24h", "0.2"),
            ("hook.present", "views", "24h", "-0.1"),
        )
    )


def test_closed_references_and_success_measures() -> None:
    with pytest.raises(ValidationError):
        EvidenceRef.model_validate({"kind": "sql_table", "id": str(uuid4())})
    with pytest.raises(ValidationError):
        SuccessMeasure.model_validate({"metric": "engagement_quality_score", "horizon": "24h"})
    with pytest.raises(ValidationError):
        SuccessMeasure.model_validate({"metric": "views", "horizon": "30d"})
    with pytest.raises(ValidationError):
        EvidenceRef.model_validate({"kind": "content", "id": str(uuid4()), "table": "x"})
    with pytest.raises(ValidationError):
        AssociationEvidence.model_validate(
            {**_association("0.5").model_dump(mode="json"), "association_policy_version": 2}
        )


def test_input_order_does_not_change_context_bytes_or_fingerprint() -> None:
    creator_id, account_id = uuid4(), uuid4()
    published = datetime(2026, 8, 1, tzinfo=UTC)
    content = tuple(
        RecentContent(
            ref=EvidenceRef(kind=EvidenceKind.CONTENT, id=identity),
            published_at=published,
            representation_ref=None,
            representation_version=None,
            representation_fingerprint=None,
            semantic_ref=None,
            semantic_producer=None,
            summary=None,
            primary_topic=None,
            hook_present=None,
            call_to_action_present=None,
            missing=(
                ContentMissingReason.REPRESENTATION_UNAVAILABLE,
                ContentMissingReason.SEMANTIC_ANNOTATION_UNAVAILABLE,
            ),
        )
        for identity in (uuid4(), uuid4())
    )
    empty = SelectionLimit(
        selected_count=0, eligible_count=0, omitted_count=0, selection_policy="fixture"
    )
    coverage = CoverageEvidence(
        content=SelectionLimit(
            selected_count=2,
            eligible_count=2,
            omitted_count=0,
            selection_policy="published_at_desc_then_uuid",
        ),
        representations=0,
        semantic_annotations=0,
        performance=empty,
        associations=empty,
    )
    quality = EvidenceQualitySummary(
        content_count=2,
        represented_count=0,
        semantic_count=0,
        performance_count=0,
        association_count=0,
        semantic_validation_status=SemanticValidationStatus.UNMEASURED,
        semantic_label_disagreement_count=0,
        semantic_producer=None,
        contradictory_associations=False,
        newest_evidence_at=None,
        oldest_evidence_at=None,
        newest_evidence_age_seconds=None,
        descriptive_only=False,
    )

    def build(rows: tuple[RecentContent, ...]):
        ordered = order_recent_content(rows)
        return seal_context(
            decision_at=datetime(2026, 9, 1, tzinfo=UTC),
            creator_scope=CreatorScope(
                creator_id=creator_id,
                social_account_id=account_id,
                provider="instagram",
                content_kind="short_video",
            ),
            creator_goal=None,
            creator_constraints=None,
            recent_content=ordered,
            performance_evidence=(),
            association_evidence=(),
            coverage_evidence=coverage,
            evidence_quality=quality,
            exclusions=(),
            allowed_evidence_refs=tuple(row.ref for row in ordered),
            allowed_success_measures=(SuccessMeasure(metric="views", horizon="24h"),),
            routing_status=RoutingStatus.GENERIC_ONLY,
        )

    first, reverse = build(content), build(tuple(reversed(content)))
    assert first.canonical_json() == reverse.canonical_json()
    assert first.context_fingerprint == reverse.context_fingerprint


def test_citation_allowlist_is_exact_and_lineage_identity_is_not_citable() -> None:
    content_id = uuid4()
    item = RecentContent(
        ref=EvidenceRef(kind=EvidenceKind.CONTENT, id=content_id),
        published_at=datetime(2026, 8, 1, tzinfo=UTC),
        representation_ref=None,
        representation_version=None,
        representation_fingerprint=None,
        semantic_ref=None,
        semantic_producer=None,
        summary=None,
        primary_topic=None,
        hook_present=None,
        call_to_action_present=None,
        missing=(ContentMissingReason.REPRESENTATION_UNAVAILABLE,),
    )
    empty = SelectionLimit(
        selected_count=0, eligible_count=0, omitted_count=0, selection_policy="fixture"
    )
    fields = dict(
        decision_at=datetime(2026, 9, 1, tzinfo=UTC),
        creator_scope=CreatorScope(
            creator_id=uuid4(),
            social_account_id=uuid4(),
            provider="instagram",
            content_kind="short_video",
        ),
        creator_goal=None,
        creator_constraints=None,
        recent_content=(item,),
        performance_evidence=(),
        association_evidence=(),
        coverage_evidence=CoverageEvidence(
            content=SelectionLimit(
                selected_count=1, eligible_count=1, omitted_count=0, selection_policy="fixture"
            ),
            representations=0,
            semantic_annotations=0,
            performance=empty,
            associations=empty,
        ),
        evidence_quality=EvidenceQualitySummary(
            content_count=1,
            represented_count=0,
            semantic_count=0,
            performance_count=0,
            association_count=0,
            semantic_validation_status=SemanticValidationStatus.UNMEASURED,
            semantic_label_disagreement_count=0,
            semantic_producer=None,
            contradictory_associations=False,
            newest_evidence_at=None,
            oldest_evidence_at=None,
            newest_evidence_age_seconds=None,
            descriptive_only=False,
        ),
        exclusions=(),
        allowed_success_measures=(),
        routing_status=RoutingStatus.GENERIC_ONLY,
    )
    with pytest.raises(ValidationError, match="allowed evidence references"):
        seal_context(**fields, allowed_evidence_refs=())
    with pytest.raises(ValidationError, match="allowed evidence references"):
        seal_context(
            **fields,
            allowed_evidence_refs=(item.ref, EvidenceRef(kind=EvidenceKind.CONTENT, id=uuid4())),
        )
    assert seal_context(**fields, allowed_evidence_refs=(item.ref,)).allowed_evidence_refs == (
        item.ref,
    )
    assert SourceIdentity(kind=SourceKind.CONTENT, id=content_id) != item.ref
