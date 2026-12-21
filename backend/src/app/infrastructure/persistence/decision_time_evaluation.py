"""Creator-scoped frozen Stage 11.5 baseline and example construction."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from statistics import median
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analytics.comparable_measurements import ComparableRawMetric
from app.analytics.decision_time_evaluation import (
    AVAILABILITY_POLICY_VERSION,
    BASELINE_POLICY_VERSION,
    DECISION_TIME_POLICY_VERSION,
    FEATURE_AVAILABILITY_POLICY_VERSION,
    LABEL_HORIZON,
    LABEL_METRIC,
    LABEL_POLICY_VERSION,
    SPLIT_POLICY_VERSION,
    AsOfResult,
    Item,
    MissingReason,
    Observation,
    as_of_baseline,
    chronological_splits,
    matured_label,
)
from app.analytics.metric_horizons import MetricHorizon
from app.content.datasets import canonical_bytes
from app.content.models import (
    AsOfPerformanceBaseline,
    AsOfPerformanceBaselineMember,
    ContentItem,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentRepresentation,
    ContentSemanticAnnotation,
    MetricSnapshot,
    PerformanceExample,
    PerformanceExampleManifest,
)
from app.content.semantic_annotations import SemanticProducer
from app.infrastructure.database import SessionLocal
from app.social.models import SocialAccount


@dataclass(frozen=True)
class CoverageRow:
    creator_id: UUID
    social_account_id: UUID
    metric_name: str
    horizon: MetricHorizon
    total_posts: int
    matured_labels: int
    missing_labels: int
    as_of_baseline_available: int
    semantic_feature_available: int
    eligible_final_examples: int
    missingness: dict[str, int]
    semantic_producer: dict[str, object] | None = None


@dataclass(frozen=True)
class BaselineEvaluation:
    total_posts: int
    eligible_count: int
    coverage: Decimal
    abstention_rate: Decimal
    mean_absolute_error: Decimal | None
    median_absolute_error: Decimal | None
    per_period: dict[str, dict[str, str | int | None]]


async def select_historical_semantic_pairs(
    session: AsyncSession,
    content_ids: list[UUID],
    evaluation_cutoff: datetime,
    producer: SemanticProducer | None,
) -> dict[UUID, tuple[ContentRepresentation, ContentSemanticAnnotation]]:
    """One exact, historically available pair per content item for both callers."""
    if not content_ids or producer is None:
        return {}
    rows = (
        await session.execute(
            select(ContentItem.id, ContentRepresentation, ContentSemanticAnnotation)
            .join(ContentMediaAsset, ContentMediaAsset.content_item_id == ContentItem.id)
            .join(
                ContentRepresentation,
                ContentRepresentation.media_asset_id == ContentMediaAsset.id,
            )
            .join(
                ContentSemanticAnnotation,
                ContentSemanticAnnotation.representation_id == ContentRepresentation.id,
            )
            .where(
                ContentItem.id.in_(content_ids),
                ContentItem.published_at.is_not(None),
                ContentMediaAsset.acquisition_state == ContentMediaAcquisitionState.STORED,
                ContentMediaAsset.sha256.is_not(None),
                ContentMediaAsset.updated_at <= evaluation_cutoff,
                ContentRepresentation.source_sha256 == ContentMediaAsset.sha256,
                ContentRepresentation.schema_version == 1,
                ContentRepresentation.representation_version == 1,
                ContentRepresentation.available_at.is_not(None),
                ContentRepresentation.available_at <= ContentItem.published_at,
                ContentSemanticAnnotation.available_at.is_not(None),
                ContentSemanticAnnotation.available_at <= ContentItem.published_at,
                ContentSemanticAnnotation.status == "completed",
                ContentSemanticAnnotation.provider == producer.provider,
                ContentSemanticAnnotation.model == producer.model,
                ContentSemanticAnnotation.runtime_version == producer.runtime_version,
                ContentSemanticAnnotation.config_version == producer.config_version,
                ContentSemanticAnnotation.prompt_template_version
                == producer.prompt_template_version,
                ContentSemanticAnnotation.annotation_schema_version
                == producer.annotation_schema_version,
            )
            .order_by(
                ContentItem.id,
                ContentRepresentation.available_at,
                ContentRepresentation.id,
                ContentSemanticAnnotation.available_at,
                ContentSemanticAnnotation.id,
            )
        )
    ).all()
    pairs: dict[UUID, tuple[ContentRepresentation, ContentSemanticAnnotation]] = {}
    for content_id, representation, annotation in rows:
        pairs.setdefault(content_id, (representation, annotation))
    return pairs


class BuildPerformanceExampleManifest:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._sessions = session_factory

    async def execute(
        self,
        *,
        creator_id: UUID,
        social_account_id: UUID,
        evaluation_cutoff: datetime,
        metric_name: str = LABEL_METRIC,
        horizon: MetricHorizon = LABEL_HORIZON,
        semantic_producer: SemanticProducer | None = None,
    ) -> PerformanceExampleManifest:
        if evaluation_cutoff.tzinfo is None or evaluation_cutoff.utcoffset() is None:
            raise ValueError("evaluation cutoff must be timezone aware")
        if metric_name != LABEL_METRIC or horizon != LABEL_HORIZON:
            raise ValueError("V1 example label is exactly 24h views")
        async with self._sessions() as session:
            account = await session.get(SocialAccount, social_account_id)
            if account is None or account.creator_id != creator_id:
                raise ValueError("account is absent or outside creator scope")
            content = tuple(
                (
                    await session.scalars(
                        select(ContentItem)
                        .where(
                            ContentItem.social_account_id == social_account_id,
                            ContentItem.created_at <= evaluation_cutoff,
                            (ContentItem.published_at <= evaluation_cutoff)
                            | ContentItem.published_at.is_(None),
                        )
                        .order_by(ContentItem.published_at, ContentItem.id)
                    )
                ).all()
            )
            ids = [item.id for item in content]
            snapshots = (
                tuple(
                    (
                        await session.scalars(
                            select(MetricSnapshot).where(MetricSnapshot.content_item_id.in_(ids))
                        )
                    ).all()
                )
                if ids
                else ()
            )
            assets = (
                tuple(
                    (
                        await session.scalars(
                            select(ContentMediaAsset)
                            .where(
                                ContentMediaAsset.content_item_id.in_(ids),
                                ContentMediaAsset.sha256.is_not(None),
                                ContentMediaAsset.acquisition_state
                                == ContentMediaAcquisitionState.STORED,
                                ContentMediaAsset.updated_at <= evaluation_cutoff,
                            )
                            .order_by(ContentMediaAsset.created_at, ContentMediaAsset.id)
                        )
                    ).all()
                )
                if ids
                else ()
            )
            semantic_pairs = await select_historical_semantic_pairs(
                session, ids, evaluation_cutoff, semantic_producer
            )
        sha_by_content: dict[UUID, str] = {}
        for asset in assets:
            if asset.sha256 is not None:
                sha_by_content.setdefault(asset.content_item_id, asset.sha256)
        items = tuple(
            Item(
                item.id,
                item.social_account_id,
                item.platform.value,
                item.kind.value,
                item.published_at,
                sha_by_content.get(item.id),
                item.created_at,
            )
            for item in content
        )
        observations = tuple(
            Observation(
                row.id,
                row.content_item_id,
                row.metric_name,
                row.metric_value,
                row.observed_at,
                max(row.metric_available_at, row.fetched_at)
                if row.metric_available_at is not None
                else None,
                row.created_at,
            )
            for row in snapshots
        )
        split = chronological_splits(items)
        baseline_rows: list[tuple[UUID, AsOfResult]] = []
        examples: list[dict[str, object]] = []
        for ordinal, item in enumerate(items):
            baseline = as_of_baseline(
                target=item,
                history=items,
                observations=observations,
                metric_name=metric_name,
                horizon=horizon,
                observation_cutoff=evaluation_cutoff,
            )
            baseline_id = (
                uuid5(NAMESPACE_URL, f"as-of-baseline-v1:{baseline.fingerprint}")
                if baseline.decision_time is not None
                else None
            )
            if baseline_id is not None:
                baseline_rows.append((baseline_id, baseline))
            label, label_reason = matured_label(
                target=item,
                observations=observations,
                evaluation_cutoff=evaluation_cutoff,
                metric_name=metric_name,
                horizon=horizon,
            )
            selected_rep, selected_ann = semantic_pairs.get(item.id, (None, None))
            semantic_available = selected_ann is not None
            feature_available_at = None
            if selected_rep is not None and selected_ann is not None:
                assert selected_rep.available_at is not None
                assert selected_ann.available_at is not None
                feature_available_at = max(selected_rep.available_at, selected_ann.available_at)
            reason = (
                label_reason
                or baseline.reason
                or (
                    MissingReason.DUPLICATE_REPOST_EXCLUSION
                    if item.published_at is not None and item.id not in split
                    else None
                )
                or (None if semantic_available else MissingReason.SEMANTIC_FEATURE_UNAVAILABLE)
            )
            error = (
                label.value - baseline.median_value
                if label is not None and baseline.median_value is not None
                else None
            )
            examples.append(
                dict(
                    ordinal=ordinal,
                    content_item_id=item.id,
                    representation_id=selected_rep.id if selected_rep else None,
                    annotation_id=selected_ann.id if selected_ann else None,
                    decision_time=item.published_at,
                    feature_available_at=feature_available_at,
                    baseline_id=baseline_id,
                    baseline_available=baseline.reason is None,
                    label_snapshot_id=label.id if label else None,
                    label_observed_at=label.observed_at if label else None,
                    label_available_at=label.available_at if label else None,
                    label_value=label.value if label else None,
                    absolute_error=abs(error) if error is not None else None,
                    signed_error=error,
                    missing_reason=reason.value if reason else None,
                    split=split.get(item.id),
                    media_sha256=item.media_sha256,
                )
            )
        fingerprint = sha256(
            canonical_bytes(
                {
                    "creator_id": str(creator_id),
                    "social_account_id": str(social_account_id),
                    "metric": metric_name,
                    "horizon": horizon.value,
                    "semantic_producer": semantic_producer.canonical()
                    if semantic_producer
                    else None,
                    "evaluation_cutoff": evaluation_cutoff.isoformat(),
                    "policy_versions": [
                        DECISION_TIME_POLICY_VERSION,
                        AVAILABILITY_POLICY_VERSION,
                        FEATURE_AVAILABILITY_POLICY_VERSION,
                        LABEL_POLICY_VERSION,
                        BASELINE_POLICY_VERSION,
                        SPLIT_POLICY_VERSION,
                    ],
                    "baselines": [str(row[0]) for row in baseline_rows],
                    "examples": [
                        {
                            key: value.isoformat()
                            if isinstance(value, datetime)
                            else str(value)
                            if isinstance(value, (UUID, Decimal))
                            else value
                            for key, value in example.items()
                        }
                        for example in examples
                    ],
                }
            )
        ).hexdigest()
        manifest_id = uuid5(NAMESPACE_URL, f"performance-examples-v1:{fingerprint}")
        async with self._sessions() as session, session.begin():
            for baseline_id, result in baseline_rows:
                inserted = await session.scalar(
                    insert(AsOfPerformanceBaseline)
                    .values(
                        id=baseline_id,
                        fingerprint=result.fingerprint,
                        creator_id=creator_id,
                        social_account_id=social_account_id,
                        target_content_item_id=result.target.id,
                        decision_time=result.decision_time,
                        metric_name=metric_name,
                        horizon=horizon.value,
                        median_value=result.median_value,
                        unavailable_reason=result.reason.value if result.reason else None,
                        member_count=len(result.members),
                        decision_time_policy_version=DECISION_TIME_POLICY_VERSION,
                        availability_policy_version=AVAILABILITY_POLICY_VERSION,
                        baseline_policy_version=BASELINE_POLICY_VERSION,
                        horizon_policy_version=1,
                    )
                    .on_conflict_do_nothing(index_elements=["fingerprint"])
                    .returning(AsOfPerformanceBaseline.id)
                )
                if inserted is not None:
                    session.add_all(
                        AsOfPerformanceBaselineMember(
                            baseline_id=baseline_id,
                            ordinal=i,
                            content_item_id=member.item.id,
                            snapshot_id=member.snapshot.id,
                            published_at=member.item.published_at,
                            observed_at=member.snapshot.observed_at,
                            available_at=member.snapshot.available_at,
                            metric_value=member.snapshot.value,
                        )
                        for i, member in enumerate(result.members)
                    )
                    await session.flush()
                    await session.execute(
                        update(AsOfPerformanceBaseline)
                        .where(AsOfPerformanceBaseline.id == baseline_id)
                        .values(is_frozen=True)
                    )
            inserted = await session.scalar(
                insert(PerformanceExampleManifest)
                .values(
                    id=manifest_id,
                    fingerprint=fingerprint,
                    creator_id=creator_id,
                    social_account_id=social_account_id,
                    metric_name=metric_name,
                    horizon=horizon.value,
                    semantic_producer=semantic_producer.canonical() if semantic_producer else None,
                    evaluation_cutoff=evaluation_cutoff,
                    decision_time_policy_version=DECISION_TIME_POLICY_VERSION,
                    availability_policy_version=AVAILABILITY_POLICY_VERSION,
                    feature_availability_policy_version=FEATURE_AVAILABILITY_POLICY_VERSION,
                    label_policy_version=LABEL_POLICY_VERSION,
                    split_policy_version=SPLIT_POLICY_VERSION,
                    example_count=len(examples),
                )
                .on_conflict_do_nothing(index_elements=["fingerprint"])
                .returning(PerformanceExampleManifest.id)
            )
            if inserted is not None:
                session.add_all(
                    PerformanceExample(manifest_id=manifest_id, **example) for example in examples
                )
                await session.flush()
                await session.execute(
                    update(PerformanceExampleManifest)
                    .where(PerformanceExampleManifest.id == manifest_id)
                    .values(is_frozen=True)
                )
            manifest = await session.get(PerformanceExampleManifest, manifest_id)
            assert manifest is not None and manifest.is_frozen
            return manifest


class PerformanceEvaluationReads:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._sessions = session_factory

    async def examples(self, creator_id: UUID, manifest_id: UUID) -> tuple[PerformanceExample, ...]:
        async with self._sessions() as session:
            manifest = await session.get(PerformanceExampleManifest, manifest_id)
            if manifest is None or manifest.creator_id != creator_id or not manifest.is_frozen:
                raise ValueError("manifest is absent or outside creator scope")
            return tuple(
                (
                    await session.scalars(
                        select(PerformanceExample)
                        .where(PerformanceExample.manifest_id == manifest_id)
                        .order_by(PerformanceExample.ordinal)
                    )
                ).all()
            )

    async def coverage(self, creator_id: UUID, manifest_id: UUID) -> CoverageRow:
        examples = await self.examples(creator_id, manifest_id)
        async with self._sessions() as session:
            manifest = await session.get(PerformanceExampleManifest, manifest_id)
            assert manifest is not None
        missing: dict[str, int] = defaultdict(int)
        for row in examples:
            if row.missing_reason:
                missing[row.missing_reason] += 1
        return CoverageRow(
            creator_id,
            manifest.social_account_id,
            manifest.metric_name,
            MetricHorizon(manifest.horizon),
            len(examples),
            sum(row.label_snapshot_id is not None for row in examples),
            sum(row.label_snapshot_id is None for row in examples),
            sum(row.baseline_available for row in examples),
            sum(row.annotation_id is not None for row in examples),
            sum(row.missing_reason is None for row in examples),
            dict(sorted(missing.items())),
            manifest.semantic_producer,
        )

    async def summary(self, creator_id: UUID, manifest_id: UUID) -> BaselineEvaluation:
        examples = await self.examples(creator_id, manifest_id)
        eligible = [
            row for row in examples if row.absolute_error is not None and row.split is not None
        ]
        count = len(examples)
        by_period: dict[str, list[PerformanceExample]] = defaultdict(list)
        for row in examples:
            if row.decision_time:
                by_period[row.decision_time.strftime("%Y-%m")].append(row)
        periods: dict[str, dict[str, str | int | None]] = {}
        for period, rows in sorted(by_period.items()):
            usable = [
                row for row in rows if row.absolute_error is not None and row.split is not None
            ]
            labels = [row.label_value for row in rows if row.label_value is not None]
            periods[period] = {
                "total": len(rows),
                "eligible": len(usable),
                "coverage": str(Decimal(len(usable)) / Decimal(len(rows))),
                "target_median": str(median(labels)) if labels else None,
                "median_absolute_error": str(
                    median(row.absolute_error for row in usable if row.absolute_error is not None)
                )
                if usable
                else None,
            }
        return BaselineEvaluation(
            count,
            len(eligible),
            Decimal(len(eligible)) / Decimal(count) if count else Decimal(0),
            Decimal(count - len(eligible)) / Decimal(count) if count else Decimal(0),
            sum(
                (row.absolute_error for row in eligible if row.absolute_error is not None),
                Decimal(0),
            )
            / Decimal(len(eligible))
            if eligible
            else None,
            median(row.absolute_error for row in eligible if row.absolute_error is not None)
            if eligible
            else None,
            periods,
        )


async def build_coverage_report(
    *,
    creator_id: UUID,
    social_account_id: UUID,
    evaluation_cutoff: datetime,
    semantic_producer: SemanticProducer | None = None,
    session_factory: async_sessionmaker[AsyncSession] = SessionLocal,
) -> tuple[CoverageRow, ...]:
    """Report every supported raw metric at every horizon; preserve abstentions."""
    if evaluation_cutoff.tzinfo is None or evaluation_cutoff.utcoffset() is None:
        raise ValueError("evaluation cutoff must be timezone aware")
    async with session_factory() as session:
        account = await session.get(SocialAccount, social_account_id)
        if account is None or account.creator_id != creator_id:
            raise ValueError("account is absent or outside creator scope")
        content = tuple(
            (
                await session.scalars(
                    select(ContentItem).where(
                        ContentItem.social_account_id == social_account_id,
                        ContentItem.created_at <= evaluation_cutoff,
                        (ContentItem.published_at <= evaluation_cutoff)
                        | ContentItem.published_at.is_(None),
                    )
                )
            ).all()
        )
        ids = [item.id for item in content]
        snapshots = (
            tuple(
                (
                    await session.scalars(
                        select(MetricSnapshot).where(MetricSnapshot.content_item_id.in_(ids))
                    )
                ).all()
            )
            if ids
            else ()
        )
        assets = (
            tuple(
                (
                    await session.scalars(
                        select(ContentMediaAsset)
                        .where(
                            ContentMediaAsset.content_item_id.in_(ids),
                            ContentMediaAsset.acquisition_state
                            == ContentMediaAcquisitionState.STORED,
                            ContentMediaAsset.sha256.is_not(None),
                            ContentMediaAsset.updated_at <= evaluation_cutoff,
                        )
                        .order_by(ContentMediaAsset.created_at, ContentMediaAsset.id)
                    )
                ).all()
            )
            if ids
            else ()
        )
        semantic_pairs = await select_historical_semantic_pairs(
            session, ids, evaluation_cutoff, semantic_producer
        )
    sha_by_content: dict[UUID, str] = {}
    for asset in assets:
        if asset.sha256 is not None:
            sha_by_content.setdefault(asset.content_item_id, asset.sha256)
    items = tuple(
        Item(
            item.id,
            item.social_account_id,
            item.platform.value,
            item.kind.value,
            item.published_at,
            sha_by_content.get(item.id),
            item.created_at,
        )
        for item in content
    )
    split = chronological_splits(items)
    observations = tuple(
        Observation(
            row.id,
            row.content_item_id,
            row.metric_name,
            row.metric_value,
            row.observed_at,
            max(row.metric_available_at, row.fetched_at)
            if row.metric_available_at is not None
            else None,
            row.created_at,
        )
        for row in snapshots
    )
    semantic_available = set(semantic_pairs)
    rows: list[CoverageRow] = []
    for metric in ComparableRawMetric:
        for horizon in MetricHorizon:
            label_count = baseline_count = final_count = 0
            missingness: dict[str, int] = defaultdict(int)
            for item in items:
                label, label_reason = matured_label(
                    target=item,
                    observations=observations,
                    evaluation_cutoff=evaluation_cutoff,
                    metric_name=metric.value,
                    horizon=horizon,
                )
                baseline = as_of_baseline(
                    target=item,
                    history=items,
                    observations=observations,
                    metric_name=metric.value,
                    horizon=horizon,
                    observation_cutoff=evaluation_cutoff,
                )
                label_count += label is not None
                baseline_count += baseline.reason is None
                reason = (
                    label_reason
                    or baseline.reason
                    or (
                        MissingReason.DUPLICATE_REPOST_EXCLUSION
                        if item.published_at is not None and item.id not in split
                        else None
                    )
                    or (
                        None
                        if item.id in semantic_available
                        else MissingReason.SEMANTIC_FEATURE_UNAVAILABLE
                    )
                )
                if reason is None:
                    final_count += 1
                else:
                    missingness[reason.value] += 1
            rows.append(
                CoverageRow(
                    creator_id,
                    social_account_id,
                    metric.value,
                    horizon,
                    len(items),
                    label_count,
                    len(items) - label_count,
                    baseline_count,
                    len(semantic_available),
                    final_count,
                    dict(sorted(missingness.items())),
                    semantic_producer.canonical() if semantic_producer else None,
                )
            )
    return tuple(rows)
