"""PostgreSQL builder and exact-source reads for Stage 10 evidence."""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from decimal import ROUND_HALF_EVEN, localcontext
from uuid import UUID

from sqlalchemy import Row, and_, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analytics.comparable_measurements import ComparableRawMetric, DerivedComparableMetric
from app.analytics.comparable_performance import (
    COMPARISON_POLICY_VERSION,
    METRIC_FORMULA_VERSION,
    MINIMUM_POPULATION,
    PERFORMANCE_EVIDENCE_SCHEMA_VERSION,
    PERFORMANCE_HORIZON_POLICY_VERSION,
    SUMMARY_QUANTUM,
    SUPPORTED_DERIVED_METRICS,
    PerformanceMember,
    PerformanceMetric,
    PerformanceValue,
    UnavailablePerformanceEvidence,
    evidence_fingerprint,
    evidence_id,
    ordered_members,
    population_fingerprint,
    summarize,
)
from app.analytics.metric_horizons import (
    METRIC_HORIZON_AGES,
    METRIC_HORIZON_TOLERANCES,
    MetricHorizon,
    MetricHorizonValue,
    MetricSnapshotObservation,
    select_metric_horizon,
    select_metric_horizon_batch,
)
from app.content.models import (
    ComparablePerformanceEvidence,
    ComparablePerformanceEvidenceMember,
    ContentItem,
    ContentMediaAsset,
    ContentRepresentation,
    MetricSnapshot,
)
from app.infrastructure.database import SessionLocal
from app.social.models import SocialAccount, SocialPlatform

_DERIVED_SOURCES = {
    DerivedComparableMetric.LIKE_RATE: ComparableRawMetric.LIKES,
    DerivedComparableMetric.COMMENT_RATE: ComparableRawMetric.COMMENTS,
    DerivedComparableMetric.SHARE_RATE: ComparableRawMetric.SHARES,
    DerivedComparableMetric.SAVE_RATE: ComparableRawMetric.SAVES,
    DerivedComparableMetric.VIEWS_PER_REACH: ComparableRawMetric.VIEWS,
}


def select_comparison_population(
    target: ContentItem,
    items: Iterable[ContentItem],
    values: Mapping[UUID, PerformanceValue],
) -> tuple[PerformanceMember, ...]:
    """Stage 10's exact earlier-publication population, also used by refresh identity."""
    return ordered_members(
        [
            values[item.id]
            for item in items
            if item.id != target.id
            and item.id in values
            and item.published_at is not None
            and target.published_at is not None
            and item.published_at < target.published_at
        ]
    )


async def select_performance_candidates(
    session: AsyncSession,
    *,
    account_id: UUID,
    platform: SocialPlatform,
    content_kind: str,
    cutoff_published_at: datetime,
    metric: PerformanceMetric,
    horizon: MetricHorizon,
) -> Sequence[Row[tuple[ContentItem, MetricSnapshot]]]:
    """Bounded exact sources for the shared retrospective Stage 10 selector."""
    source_names = _source_names(metric)
    earliest_age = func.make_interval(
        0, 0, 0, 0, 0, 0, int(METRIC_HORIZON_AGES[horizon].total_seconds())
    )
    latest_age = func.make_interval(
        0,
        0,
        0,
        0,
        0,
        0,
        int((METRIC_HORIZON_AGES[horizon] + METRIC_HORIZON_TOLERANCES[horizon]).total_seconds()),
    )
    candidates = (
        select(ContentItem, MetricSnapshot)
        .join(MetricSnapshot, MetricSnapshot.content_item_id == ContentItem.id)
        .where(
            ContentItem.social_account_id == account_id,
            ContentItem.platform == platform,
            ContentItem.kind == content_kind,
            ContentItem.published_at.is_not(None),
            ContentItem.published_at <= cutoff_published_at,
            MetricSnapshot.metric_name.in_(source_names),
            MetricSnapshot.observed_at >= ContentItem.published_at + earliest_age,
            MetricSnapshot.observed_at <= ContentItem.published_at + latest_age,
        )
        .order_by(
            ContentItem.published_at,
            ContentItem.id,
            MetricSnapshot.observed_at,
            MetricSnapshot.id,
        )
    )
    if isinstance(metric, ComparableRawMetric):
        selected = candidates
    else:
        # The same earliest complete observed_at event as the batch selector.
        # Reduce history in SQL, then let select_performance_value validate values.
        events = (
            candidates.order_by(None)
            .with_only_columns(MetricSnapshot.content_item_id, MetricSnapshot.observed_at)
            .group_by(MetricSnapshot.content_item_id, MetricSnapshot.observed_at)
            .having(func.count(func.distinct(MetricSnapshot.metric_name)) == len(source_names))
            .cte()
        )
        earliest = (
            select(events.c.content_item_id, events.c.observed_at)
            .distinct(events.c.content_item_id)
            .order_by(events.c.content_item_id, events.c.observed_at)
            .subquery()
        )
        selected = candidates.join(
            earliest,
            and_(
                earliest.c.content_item_id == MetricSnapshot.content_item_id,
                earliest.c.observed_at == MetricSnapshot.observed_at,
            ),
        )
    return (
        await session.execute(
            selected.order_by(None)
            .distinct(ContentItem.id, MetricSnapshot.metric_name)
            .order_by(
                ContentItem.id,
                MetricSnapshot.metric_name,
                MetricSnapshot.observed_at,
                MetricSnapshot.id,
            )
        )
    ).all()


class BuildComparablePerformanceEvidence:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._sessions = session_factory

    async def execute(
        self,
        *,
        creator_id: UUID,
        content_item_id: UUID,
        horizon: MetricHorizon,
        metric: PerformanceMetric,
        representation_id: UUID | None = None,
    ) -> ComparablePerformanceEvidence | UnavailablePerformanceEvidence:
        if isinstance(metric, DerivedComparableMetric) and metric not in SUPPORTED_DERIVED_METRICS:
            raise ValueError("unsupported derived metric")
        metric_name = metric.value
        async with self._sessions() as session:
            target_row = await session.execute(
                select(ContentItem, SocialAccount)
                .join(SocialAccount, ContentItem.social_account_id == SocialAccount.id)
                .where(ContentItem.id == content_item_id, SocialAccount.creator_id == creator_id)
            )
            pair = target_row.one_or_none()
            if pair is None:
                raise ValueError("content is absent or outside creator scope")
            target_item, account = pair
            if representation_id is not None:
                valid_representation = await session.scalar(
                    select(ContentRepresentation.id)
                    .join(
                        ContentMediaAsset,
                        ContentRepresentation.media_asset_id == ContentMediaAsset.id,
                    )
                    .where(
                        ContentRepresentation.id == representation_id,
                        ContentRepresentation.representation_version == 1,
                        ContentMediaAsset.content_item_id == content_item_id,
                    )
                )
                if valid_representation is None:
                    raise ValueError("representation does not belong to target content")
            if target_item.published_at is None:
                return UnavailablePerformanceEvidence(
                    "not_comparable", content_item_id, metric_name, horizon
                )
            candidate_rows = await select_performance_candidates(
                session,
                account_id=account.id,
                platform=target_item.platform,
                content_kind=target_item.kind,
                cutoff_published_at=target_item.published_at,
                metric=metric,
                horizon=horizon,
            )
            snapshots: dict[UUID, list[MetricSnapshotObservation]] = defaultdict(list)
            items: dict[UUID, ContentItem] = {target_item.id: target_item}
            for item, snapshot in candidate_rows:
                items[item.id] = item
                snapshots[item.id].append(
                    MetricSnapshotObservation(
                        snapshot.id,
                        item.id,
                        snapshot.metric_name,
                        snapshot.metric_value,
                        snapshot.observed_at,
                    )
                )
            target = select_performance_value(
                target_item, metric, horizon, tuple(snapshots[target_item.id])
            )
            if target is None:
                return UnavailablePerformanceEvidence(
                    "missing_target_observation", content_item_id, metric_name, horizon
                )
            values = {
                item_id: value
                for item_id, item in items.items()
                if (
                    value := select_performance_value(
                        item, metric, horizon, tuple(snapshots[item_id])
                    )
                )
                is not None
            }
            members = select_comparison_population(target_item, items.values(), values)
            if len(members) < MINIMUM_POPULATION:
                return UnavailablePerformanceEvidence(
                    "insufficient_population", content_item_id, metric_name, horizon, len(members)
                )
            summary = summarize(target.value, members)
            fingerprint = evidence_fingerprint(
                target=target,
                members=members,
                creator_id=creator_id,
                social_account_id=account.id,
                provider=target_item.platform.value,
                content_kind=target_item.kind.value,
                metric_name=metric_name,
                horizon=horizon,
                representation_id=representation_id,
            )
            identity = evidence_id(fingerprint)
            population_hash = population_fingerprint(
                members=members,
                creator_id=creator_id,
                social_account_id=account.id,
                provider=target_item.platform.value,
                content_kind=target_item.kind.value,
                metric_name=metric_name,
                horizon=horizon,
            )
            values = dict(
                id=identity,
                fingerprint=fingerprint,
                population_fingerprint=population_hash,
                target_content_item_id=content_item_id,
                creator_id=creator_id,
                social_account_id=account.id,
                provider=target_item.platform.value,
                content_kind=target_item.kind.value,
                representation_id=representation_id,
                metric_name=metric_name,
                metric_unit="ratio"
                if isinstance(metric, DerivedComparableMetric)
                else "milliseconds"
                if metric == ComparableRawMetric.WATCH_TIME_AVERAGE_MS
                else "count",
                horizon=horizon.value,
                schema_version=PERFORMANCE_EVIDENCE_SCHEMA_VERSION,
                horizon_policy_version=PERFORMANCE_HORIZON_POLICY_VERSION,
                comparison_policy_version=COMPARISON_POLICY_VERSION,
                metric_formula_version=METRIC_FORMULA_VERSION,
                target_published_at=target.published_at,
                target_observed_at=target.observed_at,
                target_age_seconds=target.age_seconds,
                target_snapshot_id=target.sources[0].selected_snapshot_id,
                target_denominator_snapshot_id=target.sources[1].selected_snapshot_id
                if len(target.sources) == 2
                else None,
                target_value=target.value,
                member_count=len(members),
                median_value=summary.median,
                percentile_rank=summary.percentile_rank,
                difference_from_median=summary.difference_from_median,
                ratio_to_median=summary.ratio_to_median,
            )
        async with self._sessions() as session, session.begin():
            inserted = await session.scalar(
                insert(ComparablePerformanceEvidence)
                .values(**values)
                .on_conflict_do_nothing(constraint="comparable_performance_evidence_fingerprint")
                .returning(ComparablePerformanceEvidence.id)
            )
            if inserted is not None:
                for member in members:
                    observation = member.observation
                    session.add(
                        ComparablePerformanceEvidenceMember(
                            evidence_id=identity,
                            ordinal=member.ordinal,
                            content_item_id=observation.content_item_id,
                            published_at=observation.published_at,
                            observed_at=observation.observed_at,
                            age_seconds=observation.age_seconds,
                            snapshot_id=observation.sources[0].selected_snapshot_id,
                            denominator_snapshot_id=observation.sources[1].selected_snapshot_id
                            if len(observation.sources) == 2
                            else None,
                            metric_value=observation.value,
                        )
                    )
                await session.flush()
                await session.execute(
                    update(ComparablePerformanceEvidence)
                    .where(ComparablePerformanceEvidence.id == identity)
                    .values(is_frozen=True)
                )
                from app.infrastructure.persistence.decision_refresh import (
                    ensure_current_decision_refresh,
                )

                await ensure_current_decision_refresh(
                    session, content_item_id, only_if_changed=True
                )
            evidence = await session.get(ComparablePerformanceEvidence, identity)
            assert evidence is not None and evidence.is_frozen
            return evidence


class ComparablePerformanceEvidenceReads:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._sessions = session_factory

    async def by_id(self, evidence_id: UUID) -> ComparablePerformanceEvidence | None:
        async with self._sessions() as session:
            return await session.get(ComparablePerformanceEvidence, evidence_id)

    async def by_fingerprint(self, fingerprint: str) -> ComparablePerformanceEvidence | None:
        async with self._sessions() as session:
            return await session.scalar(
                select(ComparablePerformanceEvidence).where(
                    ComparablePerformanceEvidence.fingerprint == fingerprint
                )
            )

    async def for_target(
        self, content_item_id: UUID, horizon: MetricHorizon, metric: PerformanceMetric
    ) -> tuple[ComparablePerformanceEvidence, ...]:
        async with self._sessions() as session:
            return tuple(
                (
                    await session.scalars(
                        select(ComparablePerformanceEvidence)
                        .where(
                            ComparablePerformanceEvidence.target_content_item_id == content_item_id,
                            ComparablePerformanceEvidence.horizon == horizon.value,
                            ComparablePerformanceEvidence.metric_name == metric.value,
                        )
                        .order_by(
                            ComparablePerformanceEvidence.created_at,
                            ComparablePerformanceEvidence.id,
                        )
                    )
                ).all()
            )

    async def members(self, evidence_id: UUID) -> tuple[ComparablePerformanceEvidenceMember, ...]:
        async with self._sessions() as session:
            return tuple(
                (
                    await session.scalars(
                        select(ComparablePerformanceEvidenceMember)
                        .where(ComparablePerformanceEvidenceMember.evidence_id == evidence_id)
                        .order_by(ComparablePerformanceEvidenceMember.ordinal)
                    )
                ).all()
            )


def _source_names(metric: PerformanceMetric) -> tuple[str, ...]:
    if isinstance(metric, ComparableRawMetric):
        return (metric.value,)
    return (_DERIVED_SOURCES[metric].value, ComparableRawMetric.REACH.value)


def select_performance_value(
    item: ContentItem,
    metric: PerformanceMetric,
    horizon: MetricHorizon,
    observations: tuple[MetricSnapshotObservation, ...],
) -> PerformanceValue | None:
    published_at = item.published_at
    if published_at is None or published_at.tzinfo is None or published_at.utcoffset() is None:
        return None
    sources: tuple[MetricHorizonValue, ...]
    if isinstance(metric, ComparableRawMetric):
        selected = select_metric_horizon(
            content_item_id=item.id,
            published_at=published_at,
            metric_name=metric.value,
            horizon=horizon,
            observations=observations,
        )
        sources = (selected,) if selected is not None else ()
    else:
        batch = select_metric_horizon_batch(
            content_item_id=item.id,
            published_at=published_at,
            metric_names=_source_names(metric),
            horizon=horizon,
            observations=observations,
        )
        sources = batch or ()
    if not sources or any(source.metric_value < 0 for source in sources):
        return None
    if isinstance(metric, ComparableRawMetric):
        if (
            metric != ComparableRawMetric.WATCH_TIME_AVERAGE_MS
            and sources[0].metric_value != sources[0].metric_value.to_integral_value()
        ):
            return None
        value = sources[0].metric_value
    else:
        if len(sources) != 2:
            return None
        if sources[1].metric_value <= 0:
            return None
        if any(
            source.metric_value != source.metric_value.to_integral_value() for source in sources
        ):
            return None
        with localcontext() as context:
            context.prec = 50
            value = (sources[0].metric_value / sources[1].metric_value).quantize(
                SUMMARY_QUANTUM, rounding=ROUND_HALF_EVEN
            )
    return PerformanceValue(item.id, published_at, value, sources)
