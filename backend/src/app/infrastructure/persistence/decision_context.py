"""Read-only Stage 12A selection from canonical PostgreSQL artifacts."""

from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal, TypedDict, cast
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.analytics.comparable_measurements import ComparableRawMetric, DerivedComparableMetric
from app.analytics.comparable_performance import SUPPORTED_DERIVED_METRICS
from app.analytics.metric_horizons import MetricHorizon
from app.content.datasets import canonical_bytes
from app.content.models import (
    ComparablePerformanceEvidence as PerformanceRow,
)
from app.content.models import (
    ComparablePerformanceEvidenceMember,
    ContentItem,
    ContentPerformanceAssociationMember,
    ContentRepresentation,
    ContentSemanticAnnotation,
    MetricSnapshot,
    SemanticHumanLabel,
)
from app.content.models import (
    ContentPerformanceAssociation as AssociationRow,
)
from app.content.semantic_annotations import (
    SemanticAnnotationPayloadV1,
    SemanticProducer,
    representation_fingerprint,
)
from app.decision.context import (
    ASSOCIATION_LIMIT,
    PERFORMANCE_LIMIT,
    RECENT_CONTENT_LIMIT,
    AssociationEvidence,
    AssociationGroup,
    ContentMissingReason,
    CoverageEvidence,
    CreatorConstraints,
    CreatorGoal,
    CreatorScope,
    DecisionContextV1,
    EvidenceKind,
    EvidenceQualitySummary,
    EvidenceRef,
    Exclusion,
    ExclusionReason,
    PerformanceEvidence,
    RecentContent,
    RoutingStatus,
    SelectionLimit,
    SemanticProducerIdentity,
    SemanticValidationStatus,
    SourceIdentity,
    SourceKind,
    SuccessMeasure,
    contradictory_direction_summaries,
    order_recent_content,
    seal_context,
)
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.content_representations import select_current_representations
from app.social.models import SocialAccount


@dataclass(frozen=True)
class PerformanceInput:
    """Identity metadata for the canonical Stage 12A performance selection."""

    id: UUID
    target_content_item_id: UUID
    target_published_at: datetime
    metric_name: str
    horizon: str
    available_at: datetime


def select_performance_inputs(rows: list[PerformanceInput]) -> tuple[PerformanceInput, ...]:
    """Eligible inputs only: exact definition precedence, order and evidence limit."""
    by_definition: dict[tuple[UUID, str, str], PerformanceInput] = {}
    for row in sorted(rows, key=lambda row: (-row.available_at.timestamp(), str(row.id))):
        by_definition.setdefault((row.target_content_item_id, row.metric_name, row.horizon), row)
    return tuple(
        sorted(
            by_definition.values(),
            key=lambda row: (
                -row.target_published_at.timestamp(),
                str(row.target_content_item_id),
                row.metric_name,
                row.horizon,
                str(row.id),
            ),
        )[:PERFORMANCE_LIMIT]
    )


def performance_input(row: PerformanceRow) -> PerformanceInput:
    return PerformanceInput(
        row.id,
        row.target_content_item_id,
        row.target_published_at,
        row.metric_name,
        row.horizon,
        cast(datetime, row.available_at),
    )


class DecisionContextFields(TypedDict):
    decision_at: datetime
    creator_scope: CreatorScope
    creator_goal: CreatorGoal | None
    creator_constraints: CreatorConstraints | None
    recent_content: tuple[RecentContent, ...]
    performance_evidence: tuple[PerformanceEvidence, ...]
    association_evidence: tuple[AssociationEvidence, ...]
    coverage_evidence: CoverageEvidence
    evidence_quality: EvidenceQualitySummary
    exclusions: tuple[Exclusion, ...]
    allowed_evidence_refs: tuple[EvidenceRef, ...]
    allowed_success_measures: tuple[SuccessMeasure, ...]
    routing_status: RoutingStatus


@dataclass(frozen=True)
class CanonicalSelectedInputs:
    fields: DecisionContextFields
    eligible_performance: tuple[PerformanceInput, ...]

    def semantic_data(self, prospective: list[PerformanceInput] | None = None) -> dict[str, object]:
        return semantic_input_data(
            TypeAdapter(DecisionContextFields).dump_python(self.fields, mode="json"),
            select_performance_inputs([*self.eligible_performance, *prospective])
            if prospective is not None
            else None,
        )


def semantic_input_data(
    data: dict[str, object],
    performance: tuple[PerformanceInput, ...] | None = None,
) -> dict[str, object]:
    """Selected semantics without clock aging or diagnostic omitted candidates."""
    data = dict(data)
    selected = (
        [str(row.id) for row in performance]
        if performance is not None
        else [
            cast(dict[str, str], row["ref"])["id"]
            for row in cast(list[dict[str, object]], data["performance_evidence"])
        ]
    )
    # Frozen evidence IDs address the entire immutable body and exact provenance.
    data["performance_evidence"] = selected
    refs = [
        ref
        for ref in cast(list[dict[str, str]], data["allowed_evidence_refs"])
        if ref["kind"] != EvidenceKind.PERFORMANCE_EVIDENCE.value
    ]
    refs.extend(
        {"kind": EvidenceKind.PERFORMANCE_EVIDENCE.value, "id": identity} for identity in selected
    )
    data["allowed_evidence_refs"] = sorted(refs, key=lambda ref: (ref["kind"], ref["id"]))
    coverage = cast(dict[str, object], data["coverage_evidence"])
    # Saturation is stable when an additional candidate is omitted by the limit.
    data["context_is_bounded"] = any(
        cast(dict[str, int], coverage[field])["selected_count"] >= limit
        for field, limit in (
            ("content", RECENT_CONTENT_LIMIT),
            ("performance", PERFORMANCE_LIMIT),
            ("associations", ASSOCIATION_LIMIT),
        )
    )
    for field in ("decision_at", "context_fingerprint", "exclusions", "coverage_evidence"):
        data.pop(field, None)
    quality = dict(cast(dict[str, object], data["evidence_quality"]))
    for field in ("newest_evidence_age_seconds", "newest_evidence_at", "oldest_evidence_at"):
        quality.pop(field)
    quality["performance_count"] = len(selected)
    data["routing_status"] = selection_routing(
        bool(selected),
        bool(data["association_evidence"]),
        EvidenceQualitySummary.model_validate_json(
            canonical_bytes(
                {
                    **quality,
                    "newest_evidence_at": None,
                    "oldest_evidence_at": None,
                    "newest_evidence_age_seconds": None,
                }
            )
        ),
    ).value
    data["evidence_quality"] = quality
    return data


def selection_routing(
    has_performance: bool,
    has_associations: bool,
    quality: EvidenceQualitySummary,
) -> RoutingStatus:
    if not has_performance and not has_associations:
        return RoutingStatus.GENERIC_ONLY
    if (
        has_performance
        and has_associations
        and quality.semantic_count
        and quality.semantic_validation_status == SemanticValidationStatus.VALIDATED
        and not quality.semantic_label_disagreement_count
        and not quality.contradictory_associations
    ):
        return RoutingStatus.PERSONALIZED_EXPERIMENT_READY
    return RoutingStatus.WEAK_EVIDENCE_EXPERIMENT


def _ref(kind: EvidenceKind, identity: UUID) -> EvidenceRef:
    return EvidenceRef(kind=kind, id=identity)


def _source(kind: SourceKind, identity: UUID) -> SourceIdentity:
    return SourceIdentity(kind=kind, id=identity)


def _decimal(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def _producer(row: ContentSemanticAnnotation) -> SemanticProducerIdentity:
    return SemanticProducerIdentity(
        provider=row.provider,
        model=row.model,
        runtime_version=row.runtime_version,
        config_version=row.config_version,
        prompt_template_version=cast("Literal[1]", row.prompt_template_version),
        annotation_schema_version=cast("Literal[1]", row.annotation_schema_version),
    )


def _semantic_selection_key(
    producer: SemanticProducerIdentity, represented_count: int, newest: datetime
) -> tuple[int, datetime, bytes]:
    return represented_count, newest, canonical_bytes(producer.model_dump(mode="json"))


async def select_semantic_annotations(
    session: AsyncSession,
    rep_ids: list[UUID],
    decision_at: datetime,
    explicit: SemanticProducer | None,
    exclusions: dict[str, int],
) -> tuple[tuple[ContentSemanticAnnotation, ...], SemanticProducer | None]:
    """Same Stage 12 producer policy; aggregate metadata and load winning bodies only."""
    if not rep_ids:
        return (), explicit
    ann = ContentSemanticAnnotation
    supported = and_(ann.annotation_schema_version == 1, ann.prompt_template_version == 1)
    predicates = {
        "unsupported_semantic_version": ~supported,
        "semantic_availability_unknown": and_(supported, ann.available_at.is_(None)),
        "semantic_not_yet_available": and_(supported, ann.available_at > decision_at),
        "semantic_incomplete": and_(
            supported, ann.available_at <= decision_at, ann.status != "completed"
        ),
    }
    counts = (
        (
            await session.execute(
                select(
                    *[
                        func.count().filter(predicate).label(reason)
                        for reason, predicate in predicates.items()
                    ]
                ).where(ann.representation_id.in_(rep_ids))
            )
        )
        .mappings()
        .one()
    )
    for reason in predicates:
        if counts[reason]:
            exclusions[reason] += counts[reason]
    usable = and_(
        supported,
        ann.available_at <= decision_at,
        ann.status == "completed",
        ann.representation_id.in_(rep_ids),
    )
    columns = (
        ann.provider,
        ann.model,
        ann.runtime_version,
        ann.config_version,
        ann.prompt_template_version,
        ann.annotation_schema_version,
    )
    groups = await session.stream(
        select(
            *columns,
            func.count(func.distinct(ann.representation_id)).label("represented"),
            func.max(ann.available_at).label("newest"),
            func.count().label("rows"),
        )
        .where(usable)
        .group_by(*columns)
    )
    pinned = SemanticProducerIdentity.model_validate(explicit.canonical()) if explicit else None
    winner_key: tuple[int, datetime, bytes] | None = None
    eligible_count = selected_count = 0
    async for row in groups.mappings():
        producer = SemanticProducerIdentity(
            provider=row.provider,
            model=row.model,
            runtime_version=row.runtime_version,
            config_version=row.config_version,
            prompt_template_version=1,
            annotation_schema_version=1,
        )
        eligible_count += row.rows
        if explicit is not None:
            if producer == pinned:
                selected_count = row.rows
        else:
            key = _semantic_selection_key(producer, row.represented, row.newest)
            if winner_key is None or key > winner_key:
                pinned, winner_key, selected_count = producer, key, row.rows
    if eligible_count != selected_count:
        exclusions["semantic_producer_mismatch"] += eligible_count - selected_count
    if pinned is None:
        return (), explicit
    rows = tuple(
        (
            await session.scalars(
                select(ann)
                .where(
                    usable,
                    ann.provider == pinned.provider,
                    ann.model == pinned.model,
                    ann.runtime_version == pinned.runtime_version,
                    ann.config_version == pinned.config_version,
                )
                .distinct(ann.representation_id)
                .order_by(ann.representation_id, ann.available_at.desc(), ann.id)
            )
        ).all()
    )
    return rows, SemanticProducer(**pinned.model_dump())


@dataclass(frozen=True)
class _SemanticLabelSummary:
    representation_id: UUID
    annotation_id: UUID | None
    field: str
    label: str
    label_count: int


def _limit(selected: int, eligible: int, policy: str) -> SelectionLimit:
    return SelectionLimit(
        selected_count=selected,
        eligible_count=eligible,
        omitted_count=eligible - selected,
        selection_policy=policy,
    )


def _supported_measure(metric: str, unit: str, horizon: str) -> bool:
    if horizon not in {value.value for value in MetricHorizon}:
        return False
    if metric == ComparableRawMetric.WATCH_TIME_AVERAGE_MS:
        return unit == "milliseconds"
    if metric in {value.value for value in ComparableRawMetric}:
        return unit == "count"
    return metric in {value.value for value in SUPPORTED_DERIVED_METRICS} and unit == "ratio"


def _metric(metric: str) -> ComparableRawMetric | DerivedComparableMetric:
    try:
        return ComparableRawMetric(metric)
    except ValueError:
        return DerivedComparableMetric(metric)


def performance_availability_reason(decision_at: datetime):
    """Check exact source metadata in SQL, without loading per-artifact history."""
    evidence, member, snapshot = PerformanceRow, ComparablePerformanceEvidenceMember, MetricSnapshot

    def invalid_source(predicate: ColumnElement[bool]) -> ColumnElement[bool]:
        target = (
            select(snapshot.id)
            .where(
                or_(
                    snapshot.id == evidence.target_snapshot_id,
                    snapshot.id == evidence.target_denominator_snapshot_id,
                ),
                predicate,
            )
            .correlate(evidence)
            .exists()
        )
        population = (
            select(snapshot.id)
            .select_from(member)
            .join(
                snapshot,
                or_(
                    snapshot.id == member.snapshot_id,
                    snapshot.id == member.denominator_snapshot_id,
                ),
            )
            .where(member.evidence_id == evidence.id, predicate)
            .correlate(evidence)
            .exists()
        )
        return or_(target, population)

    # Exact source foreign keys guarantee existence. Count and availability checks
    # use the evidence/member and snapshot primary-key indexes, never history bodies.
    member_count = (
        select(func.count())
        .select_from(member)
        .where(member.evidence_id == evidence.id)
        .correlate(evidence)
        .scalar_subquery()
    )
    return case(
        (
            or_(~evidence.is_frozen, evidence.available_at.is_(None)),
            ExclusionReason.PERFORMANCE_ARTIFACT_AVAILABILITY_UNKNOWN.value,
        ),
        (
            evidence.available_at > decision_at,
            ExclusionReason.PERFORMANCE_ARTIFACT_AFTER_DECISION.value,
        ),
        (
            member_count != evidence.member_count,
            ExclusionReason.PERFORMANCE_PROVENANCE_INCOMPLETE.value,
        ),
        (
            invalid_source(snapshot.metric_available_at.is_(None)),
            ExclusionReason.PERFORMANCE_SOURCE_AVAILABILITY_UNKNOWN.value,
        ),
        (
            invalid_source(
                or_(
                    snapshot.metric_available_at > decision_at,
                    snapshot.fetched_at > decision_at,
                    snapshot.observed_at > decision_at,
                )
            ),
            ExclusionReason.PERFORMANCE_SOURCE_AFTER_DECISION.value,
        ),
        else_=None,
    )


class SqlAlchemyDecisionContextReadRepository:
    """One short read session; no source artifacts are written or recalculated."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] = SessionLocal,
        *,
        session: AsyncSession | None = None,
    ) -> None:
        self._sessions = session_factory
        self._session = session

    @asynccontextmanager
    async def _read_session(self):
        if self._session is not None:
            yield self._session
        else:
            async with self._sessions() as session:
                yield session

    async def select_inputs(
        self,
        *,
        creator_id: UUID,
        social_account_id: UUID,
        decision_at: datetime,
        goal: CreatorGoal | None = None,
        constraints: CreatorConstraints | None = None,
        semantic_producer: SemanticProducer | None = None,
        required_evidence_refs: tuple[EvidenceRef, ...] = (),
    ) -> CanonicalSelectedInputs:
        if decision_at.tzinfo is None or decision_at.utcoffset() is None:
            raise ValueError("decision_at must be timezone aware")
        if semantic_producer is not None and semantic_producer.annotation_schema_version != 1:
            raise ValueError("unsupported semantic producer contract")
        exclusions: dict[str, int] = defaultdict(int)
        async with self._read_session() as session:
            account = await session.get(SocialAccount, social_account_id)
            if account is None or account.creator_id != creator_id:
                raise ValueError("social account is absent or outside creator scope")
            scope = CreatorScope(
                creator_id=creator_id,
                social_account_id=social_account_id,
                provider=account.platform.value,
                content_kind="short_video",
            )
            content_query = select(ContentItem).where(
                ContentItem.social_account_id == social_account_id,
                ContentItem.platform == account.platform,
                ContentItem.kind == "short_video",
                ContentItem.published_at.is_not(None),
                ContentItem.published_at <= decision_at,
                ContentItem.created_at <= decision_at,
            )
            content_count = await session.scalar(
                select(func.count()).select_from(content_query.subquery())
            )
            items = tuple(
                (
                    await session.scalars(
                        content_query.order_by(
                            ContentItem.published_at.desc(), ContentItem.id
                        ).limit(RECENT_CONTENT_LIMIT)
                    )
                ).all()
            )
            item_ids = [item.id for item in items]
            # One Stage 9 currentness authority for explicit and automatic contexts.
            recent_reps = await select_current_representations(session, item_ids)
            rep_rows = [recent_reps.get(identity, (None, None)) for identity in item_ids]
            representations: dict[UUID, ContentRepresentation] = {}
            for asset, rep in rep_rows:
                if asset is None or rep is None:
                    continue
                if rep.available_at is None:
                    exclusions["representation_availability_unknown"] += 1
                elif rep.available_at > decision_at:
                    exclusions["representation_not_yet_available"] += 1
                elif asset.updated_at > decision_at:
                    exclusions["media_not_yet_stored"] += 1
                else:
                    representations[asset.content_item_id] = rep
            rep_ids = [row.id for row in representations.values()]
            ann_rows, semantic_producer = await select_semantic_annotations(
                session, rep_ids, decision_at, semantic_producer, exclusions
            )
            usable_annotations: list[ContentSemanticAnnotation] = []
            for row in ann_rows:
                if row.annotation_schema_version != 1 or row.prompt_template_version != 1:
                    exclusions["unsupported_semantic_version"] += 1
                elif row.available_at is None:
                    exclusions["semantic_availability_unknown"] += 1
                elif row.available_at > decision_at:
                    exclusions["semantic_not_yet_available"] += 1
                elif row.status != "completed":
                    exclusions["semantic_incomplete"] += 1
                else:
                    usable_annotations.append(row)
            if semantic_producer is not None:
                pinned = SemanticProducerIdentity.model_validate(semantic_producer.canonical())
            elif usable_annotations:
                producer_groups: dict[bytes, list[ContentSemanticAnnotation]] = defaultdict(list)
                for row in usable_annotations:
                    producer_groups[canonical_bytes(_producer(row).model_dump(mode="json"))].append(
                        row
                    )
                chosen = max(
                    producer_groups,
                    key=lambda identity: _semantic_selection_key(
                        _producer(producer_groups[identity][0]),
                        len({row.representation_id for row in producer_groups[identity]}),
                        max(
                            cast("datetime", row.available_at) for row in producer_groups[identity]
                        ),
                    ),
                )
                pinned = _producer(producer_groups[chosen][0])
            else:
                pinned = None
            annotations: dict[UUID, ContentSemanticAnnotation] = {}
            for row in usable_annotations:
                if _producer(row) != pinned:
                    exclusions["semantic_producer_mismatch"] += 1
                elif row.representation_id not in annotations:
                    annotations[row.representation_id] = row
            labels: tuple[_SemanticLabelSummary, ...] = ()
            if annotations:
                label = SemanticHumanLabel
                columns = (label.representation_id, label.annotation_id, label.field, label.label)
                grouped = (
                    (
                        await session.execute(
                            select(*columns, func.count().label("label_count"))
                            .where(
                                label.representation_id.in_(rep_ids),
                                label.created_at <= decision_at,
                                label.schema_version == 1,
                                or_(
                                    label.annotation_id.is_(None),
                                    label.annotation_id.in_(
                                        [row.id for row in annotations.values()]
                                    ),
                                ),
                            )
                            .group_by(*columns)
                        )
                    )
                    .mappings()
                    .all()
                )
                labels = tuple(_SemanticLabelSummary(**dict(row)) for row in grouped)
            recent: list[RecentContent] = []
            for item in items:
                rep = representations.get(item.id)
                ann = annotations.get(rep.id) if rep else None
                payload = SemanticAnnotationPayloadV1.model_validate(ann.payload) if ann else None
                missing: list[ContentMissingReason] = []
                if rep is None:
                    missing.append(ContentMissingReason.REPRESENTATION_UNAVAILABLE)
                if ann is None:
                    missing.append(ContentMissingReason.SEMANTIC_ANNOTATION_UNAVAILABLE)
                recent.append(
                    RecentContent(
                        ref=_ref(EvidenceKind.CONTENT, item.id),
                        published_at=cast("datetime", item.published_at),
                        representation_ref=_ref(EvidenceKind.REPRESENTATION, rep.id)
                        if rep
                        else None,
                        representation_version=cast("Literal[1]", rep.representation_version)
                        if rep
                        else None,
                        representation_fingerprint=representation_fingerprint(rep) if rep else None,
                        semantic_ref=_ref(EvidenceKind.SEMANTIC_ANNOTATION, ann.id)
                        if ann
                        else None,
                        semantic_producer=_producer(ann) if ann else None,
                        summary=payload.content_summary.text
                        if payload and payload.content_summary
                        else None,
                        primary_topic=payload.primary_topic.text
                        if payload and payload.primary_topic
                        else None,
                        hook_present=payload.hook.present if payload else None,
                        call_to_action_present=payload.call_to_action.present if payload else None,
                        missing=tuple(missing),
                    )
                )
            # Prime currentness for all evidence targets in one bounded SQL query set.
            evidence_targets = list(
                (
                    await session.scalars(
                        select(PerformanceRow.target_content_item_id)
                        .where(
                            PerformanceRow.creator_id == creator_id,
                            PerformanceRow.social_account_id == social_account_id,
                            PerformanceRow.is_frozen.is_(True),
                        )
                        .distinct()
                    )
                ).all()
            )
            evidence_reps = await select_current_representations(session, evidence_targets)
            performance_rows = await session.stream(
                select(PerformanceRow, performance_availability_reason(decision_at))
                .join(ContentItem, ContentItem.id == PerformanceRow.target_content_item_id)
                .where(
                    PerformanceRow.creator_id == creator_id,
                    PerformanceRow.social_account_id == social_account_id,
                    PerformanceRow.provider == scope.provider,
                    PerformanceRow.content_kind == scope.content_kind,
                    ContentItem.social_account_id == social_account_id,
                    ContentItem.platform == account.platform,
                    ContentItem.kind == scope.content_kind,
                    PerformanceRow.target_observed_at <= decision_at,
                    PerformanceRow.is_frozen.is_(True),
                )
                .order_by(
                    PerformanceRow.target_published_at.desc(),
                    PerformanceRow.target_content_item_id,
                    PerformanceRow.metric_name,
                    PerformanceRow.horizon,
                    PerformanceRow.available_at.desc().nulls_last(),
                    PerformanceRow.id,
                )
            )
            current_reps = {identity: rep for identity, (_, rep) in evidence_reps.items()}

            eligible_by_definition: dict[tuple[UUID, str, str], PerformanceRow] = {}

            async for row, availability in performance_rows:
                if row.representation_id is not None:
                    current_rep = current_reps.get(row.target_content_item_id)
                    if current_rep is None or current_rep.id != row.representation_id:
                        exclusions[ExclusionReason.REPRESENTATION_SOURCE_MISMATCH.value] += 1
                        continue

                if (
                    row.schema_version,
                    row.horizon_policy_version,
                    row.comparison_policy_version,
                    row.metric_formula_version,
                ) != (1, 1, 1, 1):
                    exclusions["unsupported_performance_version"] += 1
                elif not _supported_measure(row.metric_name, row.metric_unit, row.horizon):
                    exclusions["unsupported_performance_measure"] += 1
                else:
                    reason = ExclusionReason(availability) if availability is not None else None
                    if reason is not None:
                        exclusions[reason.value] += 1
                    else:
                        key = (row.target_content_item_id, row.metric_name, row.horizon)
                        if key not in eligible_by_definition:
                            eligible_by_definition[key] = row
            eligible_perf = list(eligible_by_definition.values())
            selected_perf = [
                eligible_by_definition[(row.target_content_item_id, row.metric_name, row.horizon)]
                for row in select_performance_inputs(
                    [performance_input(row) for row in eligible_perf]
                )
            ]
            performance = tuple(
                PerformanceEvidence(
                    ref=_ref(EvidenceKind.PERFORMANCE_EVIDENCE, row.id),
                    target_content_source=_source(SourceKind.CONTENT, row.target_content_item_id),
                    representation_source=_source(SourceKind.REPRESENTATION, row.representation_id)
                    if row.representation_id
                    else None,
                    metric=_metric(row.metric_name),
                    unit=cast("Literal['count', 'milliseconds', 'ratio']", row.metric_unit),
                    horizon=MetricHorizon(row.horizon),
                    target_value=cast("str", _decimal(row.target_value)),
                    historical_median=cast("str", _decimal(row.median_value)),
                    difference_from_median=cast("str", _decimal(row.difference_from_median)),
                    ratio_to_median=_decimal(row.ratio_to_median),
                    percentile_rank=cast("str", _decimal(row.percentile_rank)),
                    member_count=row.member_count,
                    target_published_at=row.target_published_at,
                    target_observed_at=row.target_observed_at,
                    available_at=cast("datetime", row.available_at),
                    schema_version=cast("Literal[1]", row.schema_version),
                    horizon_policy_version=cast("Literal[1]", row.horizon_policy_version),
                    comparison_policy_version=cast("Literal[1]", row.comparison_policy_version),
                    metric_formula_version=cast("Literal[1]", row.metric_formula_version),
                )
                for row in selected_perf
            )
            association_rows = await session.stream_scalars(
                select(AssociationRow)
                .where(
                    AssociationRow.creator_id == creator_id,
                    AssociationRow.social_account_id == social_account_id,
                    AssociationRow.provider == scope.provider,
                    AssociationRow.content_kind == scope.content_kind,
                    AssociationRow.is_frozen.is_(True),
                )
                .order_by(
                    AssociationRow.analysis_cutoff_published_at.desc(),
                    AssociationRow.feature,
                    AssociationRow.metric_name,
                    AssociationRow.horizon,
                    AssociationRow.available_at.desc().nulls_last(),
                    AssociationRow.id,
                )
            )

            async def compatible_associations():
                async for row in association_rows:
                    if row.available_at is None:
                        exclusions[
                            ExclusionReason.ASSOCIATION_ARTIFACT_AVAILABILITY_UNKNOWN.value
                        ] += 1
                        continue
                    if row.available_at > decision_at:
                        exclusions[ExclusionReason.ASSOCIATION_ARTIFACT_AFTER_DECISION.value] += 1
                        continue
                    definition = row.definition
                    producer_data = definition.get("semantic_producer")
                    versions = tuple(
                        definition.get(key)
                        for key in (
                            "performance_schema_version",
                            "horizon_policy_version",
                            "comparison_policy_version",
                            "metric_formula_version",
                        )
                    )
                    if (row.schema_version, row.association_policy_version, *versions) != (
                        1,
                        1,
                        1,
                        1,
                        1,
                        1,
                    ):
                        exclusions["unsupported_association_version"] += 1
                    elif (
                        row.feature
                        not in {"hook.present", "call_to_action.present", "primary_topic"}
                        or row.performance_signal != "ratio_to_baseline_median"
                    ) or any(
                        definition.get(key) != value
                        for key, value in (
                            ("creator_id", str(creator_id)),
                            ("social_account_id", str(social_account_id)),
                            ("provider", scope.provider),
                            ("content_kind", scope.content_kind),
                            ("feature", row.feature),
                            ("metric_name", row.metric_name),
                            ("metric_unit", row.metric_unit),
                            ("horizon", row.horizon),
                            ("performance_signal", row.performance_signal),
                            (
                                "analysis_cutoff_published_at",
                                row.analysis_cutoff_published_at.isoformat(),
                            ),
                        )
                    ):
                        exclusions["unsupported_association_definition"] += 1
                    elif pinned is None or producer_data != pinned.model_dump(mode="json"):
                        exclusions["association_producer_mismatch"] += 1
                    elif not _supported_measure(row.metric_name, row.metric_unit, row.horizon):
                        exclusions["unsupported_association_measure"] += 1
                    else:
                        yield row

            async def provenance_batches():
                batch: list[AssociationRow] = []
                async for candidate in compatible_associations():
                    batch.append(candidate)
                    if len(batch) == 100:
                        yield batch
                        batch = []
                if batch:
                    yield batch

            eligible_assoc: list[AssociationRow] = []
            eligible_assoc_count = 0
            async for batch in provenance_batches():
                all_members = (
                    await session.scalars(
                        select(ContentPerformanceAssociationMember).where(
                            ContentPerformanceAssociationMember.association_id.in_(
                                [r.id for r in batch]
                            )
                        )
                    )
                ).all()
                annotations_by_id = {
                    ann.id: ann
                    for ann in (
                        await session.scalars(
                            select(ContentSemanticAnnotation).where(
                                ContentSemanticAnnotation.id.in_(
                                    {m.annotation_id for m in all_members}
                                )
                            )
                        )
                    ).all()
                }
                representations_by_id = {
                    rep.id: rep
                    for rep in (
                        await session.scalars(
                            select(ContentRepresentation).where(
                                ContentRepresentation.id.in_(
                                    {m.representation_id for m in all_members}
                                )
                            )
                        )
                    ).all()
                }
                sources = (
                    await session.execute(
                        select(PerformanceRow, performance_availability_reason(decision_at)).where(
                            PerformanceRow.id.in_({m.performance_evidence_id for m in all_members})
                        )
                    )
                ).all()
                performance_by_id = {source.id: source for source, _ in sources}
                source_availability = {
                    source.id: ExclusionReason(reason) if reason else None
                    for source, reason in sources
                }
                missing_current_ids = list(
                    {m.content_item_id for m in all_members} - current_reps.keys()
                )
                extra_reps = await select_current_representations(session, missing_current_ids)
                current_reps.update({identity: rep for identity, (_, rep) in extra_reps.items()})
                members_by_association: dict[UUID, list[ContentPerformanceAssociationMember]] = (
                    defaultdict(list)
                )
                for member in all_members:
                    members_by_association[member.association_id].append(member)
                for row in batch:
                    members = members_by_association[row.id]
                    anns = [
                        annotations_by_id[i]
                        for i in {m.annotation_id for m in members}
                        if i in annotations_by_id
                    ]
                    reps = [
                        representations_by_id[i]
                        for i in {m.representation_id for m in members}
                        if i in representations_by_id
                    ]
                    stage10_ids = {m.performance_evidence_id for m in members}
                    stage10_rows = [
                        performance_by_id[i] for i in stage10_ids if i in performance_by_id
                    ]
                    if (
                        len(members) != row.member_count
                        or len(anns) != row.member_count
                        or len(reps) != row.member_count
                        or len(stage10_rows) != len(stage10_ids)
                    ):
                        exclusions["association_provenance_incomplete"] += 1
                    elif any(
                        ann.available_at is None
                        or ann.available_at > decision_at
                        or ann.annotation_schema_version != 1
                        or ann.prompt_template_version != 1
                        or _producer(ann) != pinned
                        for ann in anns
                    ):
                        exclusions["association_semantic_availability_or_producer"] += 1
                    elif any(
                        rep.available_at is None or rep.available_at > decision_at for rep in reps
                    ) or any(
                        [
                            (current_rep := current_reps.get(member.content_item_id)) is None
                            or current_rep.id != member.representation_id
                            for member in members
                        ]
                    ):
                        exclusions["association_representation_availability"] += 1
                    else:
                        source_reasons = [source_availability[source.id] for source in stage10_rows]
                        if (
                            any(
                                source.creator_id != creator_id
                                or source.social_account_id != social_account_id
                                or source.metric_name != row.metric_name
                                or source.metric_unit != row.metric_unit
                                or source.horizon != row.horizon
                                for source in stage10_rows
                            )
                            or ExclusionReason.PERFORMANCE_PROVENANCE_INCOMPLETE in source_reasons
                        ):
                            exclusions["association_provenance_incomplete"] += 1
                        elif any(
                            reason
                            in {
                                ExclusionReason.PERFORMANCE_ARTIFACT_AVAILABILITY_UNKNOWN,
                                ExclusionReason.PERFORMANCE_SOURCE_AVAILABILITY_UNKNOWN,
                            }
                            for reason in source_reasons
                        ):
                            exclusions[
                                ExclusionReason.ASSOCIATION_SOURCE_AVAILABILITY_UNKNOWN.value
                            ] += 1
                        elif any(reason is not None for reason in source_reasons):
                            exclusions[ExclusionReason.ASSOCIATION_SOURCE_AFTER_DECISION.value] += 1
                        else:
                            eligible_assoc_count += 1
                            eligible_assoc.append(row)
                            eligible_assoc.sort(
                                key=lambda row: (
                                    -row.analysis_cutoff_published_at.timestamp(),
                                    row.feature,
                                    row.metric_name,
                                    row.horizon,
                                    -cast("datetime", row.available_at).timestamp(),
                                    str(row.id),
                                )
                            )
                            del eligible_assoc[ASSOCIATION_LIMIT:]

            eligible_assoc.sort(
                key=lambda row: (
                    -row.analysis_cutoff_published_at.timestamp(),
                    row.feature,
                    row.metric_name,
                    row.horizon,
                    -cast("datetime", row.available_at).timestamp(),
                    str(row.id),
                )
            )
            selected_assoc = eligible_assoc[:ASSOCIATION_LIMIT]
            associations = tuple(
                AssociationEvidence(
                    ref=_ref(EvidenceKind.ASSOCIATION_EVIDENCE, row.id),
                    schema_version=cast("Literal[1]", row.schema_version),
                    association_policy_version=cast("Literal[1]", row.association_policy_version),
                    performance_schema_version=1,
                    horizon_policy_version=1,
                    comparison_policy_version=1,
                    metric_formula_version=1,
                    feature=cast(
                        "Literal['hook.present', 'call_to_action.present', 'primary_topic']",
                        row.feature,
                    ),
                    metric=_metric(row.metric_name),
                    unit=cast("Literal['count', 'milliseconds', 'ratio']", row.metric_unit),
                    horizon=MetricHorizon(row.horizon),
                    eligible_count=row.eligible_count,
                    candidate_count=row.candidate_count,
                    groups=tuple(
                        AssociationGroup.model_validate(group)
                        for group in cast("list[object]", row.summary["groups"])
                    ),
                    median_difference=cast("str | None", row.summary.get("median_difference")),
                    median_ratio=cast("str | None", row.summary.get("median_ratio")),
                    sparse_group_count=row.sparse_group_count,
                    excluded_missing_feature=row.excluded_missing_feature,
                    excluded_missing_performance=row.excluded_missing_performance,
                    producer=cast("SemanticProducerIdentity", pinned),
                    analysis_cutoff_published_at=row.analysis_cutoff_published_at,
                    available_at=cast("datetime", row.available_at),
                )
                for row in selected_assoc
            )
        selected_annotation_ids = {item.semantic_ref.id for item in recent if item.semantic_ref}
        labels_by_annotation: dict[UUID, set[str]] = defaultdict(set)
        observed_labels: set[UUID] = set()
        label_disagreements = 0
        for item in recent:
            if item.semantic_ref is None or item.representation_ref is None:
                continue
            annotation = annotations[item.representation_ref.id]
            payload = SemanticAnnotationPayloadV1.model_validate(annotation.payload)
            for label in labels:
                if label.representation_id == item.representation_ref.id and (
                    label.annotation_id is None or label.annotation_id == item.semantic_ref.id
                ):
                    observed_labels.add(item.semantic_ref.id)
                    if label.field == "hook.present":
                        agrees = label.label == str(payload.hook.present).lower()
                    elif label.field == "call_to_action.present":
                        agrees = label.label == str(payload.call_to_action.present).lower()
                    else:
                        agrees = label.label == "agree"
                    if agrees:
                        labels_by_annotation[item.semantic_ref.id].add(label.field)
                    elif label.label in {"true", "false", "disagree"}:
                        label_disagreements += label.label_count
        fully_labeled = {
            annotation_id
            for annotation_id, fields in labels_by_annotation.items()
            if {"hook.present", "call_to_action.present", "primary_topic_agreement"} <= fields
        }
        validation = (
            SemanticValidationStatus.UNMEASURED
            if not observed_labels
            else SemanticValidationStatus.VALIDATED
            if fully_labeled == selected_annotation_ids and not label_disagreements
            else SemanticValidationStatus.PARTIALLY_VALIDATED
        )
        contradictory = contradictory_direction_summaries(
            (
                row.feature,
                row.metric_name,
                row.horizon,
                cast("str | None", row.summary.get("median_difference")),
            )
            for row in eligible_assoc
        )
        times = [row.available_at for row in performance] + [
            row.available_at for row in associations
        ]
        times += [ann.available_at for ann in annotations.values() if ann.available_at is not None]
        newest = max(times) if times else None
        oldest = min(times) if times else None
        quality = EvidenceQualitySummary(
            content_count=len(recent),
            represented_count=sum(row.representation_ref is not None for row in recent),
            semantic_count=len(selected_annotation_ids),
            performance_count=len(performance),
            association_count=len(associations),
            semantic_validation_status=validation,
            semantic_label_disagreement_count=label_disagreements,
            semantic_producer=pinned if selected_annotation_ids else None,
            contradictory_associations=contradictory,
            newest_evidence_at=newest,
            oldest_evidence_at=oldest,
            newest_evidence_age_seconds=int((decision_at - newest).total_seconds())
            if newest
            else None,
            descriptive_only=bool(associations),
        )
        routing = selection_routing(bool(performance), bool(associations), quality)
        refs: set[EvidenceRef] = {row.ref for row in recent}
        refs.update(row.representation_ref for row in recent if row.representation_ref)
        refs.update(row.semantic_ref for row in recent if row.semantic_ref)
        refs.update(row.ref for row in performance)
        refs.update(row.ref for row in associations)
        allowed_refs = tuple(sorted(refs, key=lambda ref: (ref.kind.value, str(ref.id))))
        if not set(required_evidence_refs).issubset(refs):
            raise ValueError("required evidence reference is not selected in this scope")
        measures = tuple(
            SuccessMeasure(
                metric=metric,
                horizon=horizon,
            )
            for metric in ("views", "reach")
            for horizon in ("24h", "72h", "7d")
        )
        fields = DecisionContextFields(
            decision_at=decision_at,
            creator_scope=scope,
            creator_goal=goal,
            creator_constraints=constraints,
            recent_content=order_recent_content(tuple(recent)),
            performance_evidence=performance,
            association_evidence=associations,
            coverage_evidence=CoverageEvidence(
                content=_limit(
                    len(recent), cast("int", content_count), "published_at_desc_then_uuid"
                ),
                representations=quality.represented_count,
                semantic_annotations=quality.semantic_count,
                performance=_limit(
                    len(performance), len(eligible_perf), "target_publication_desc_then_identity"
                ),
                associations=_limit(
                    len(associations), eligible_assoc_count, "cutoff_desc_then_definition"
                ),
            ),
            evidence_quality=quality,
            exclusions=tuple(
                Exclusion(reason=ExclusionReason(name), count=count)
                for name, count in sorted(exclusions.items())
            ),
            allowed_evidence_refs=allowed_refs,
            allowed_success_measures=measures,
            routing_status=routing,
        )

        return CanonicalSelectedInputs(
            fields, tuple(performance_input(row) for row in eligible_perf)
        )

    async def read_context(
        self,
        *,
        creator_id: UUID,
        social_account_id: UUID,
        decision_at: datetime,
        goal: CreatorGoal | None = None,
        constraints: CreatorConstraints | None = None,
        semantic_producer: SemanticProducer | None = None,
        required_evidence_refs: tuple[EvidenceRef, ...] = (),
    ) -> DecisionContextV1:
        selected = await self.select_inputs(
            creator_id=creator_id,
            social_account_id=social_account_id,
            decision_at=decision_at,
            goal=goal,
            constraints=constraints,
            semantic_producer=semantic_producer,
            required_evidence_refs=required_evidence_refs,
        )
        return seal_context(**selected.fields)
