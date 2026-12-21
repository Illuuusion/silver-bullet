"""Canonical fact handoff, pinned automatic lineage, and source-fenced publication."""

import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import cast
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from app.analytics.comparable_measurements import ComparableRawMetric
from app.analytics.comparable_performance import (
    MINIMUM_POPULATION,
    SUPPORTED_DERIVED_METRICS,
    evidence_fingerprint,
    evidence_id,
)
from app.analytics.content_performance_associations import (
    AssociationAnalysisDefinitionV1,
    SemanticFeature,
)
from app.analytics.metric_horizons import (
    METRIC_HORIZON_AGES,
    METRIC_HORIZON_TOLERANCES,
    MetricHorizon,
    MetricSnapshotObservation,
)
from app.content.datasets import canonical_bytes
from app.content.models import (
    ContentItem,
    ContentSemanticAnnotation,
    SemanticHumanLabel,
)
from app.content.semantic_annotations import SemanticProducer
from app.decision.context import DecisionContextV1
from app.decision.decision import DecisionInsertV1, DecisionV1, Producer
from app.decision.generate import DecisionGenerationError, DecisionProvider
from app.decision.refresh import (
    AUTOMATIC_CONTENT_LIMIT,
    DECISION_REFRESH_REQUESTED,
    DecisionRefreshBusy,
    DecisionRefreshInput,
    InvalidDecisionRefresh,
    RefreshCurrentDecision,
    RefreshReadiness,
    RefreshResult,
    RefreshStatus,
    StaleDecisionRefresh,
)
from app.infrastructure.database import Base, SessionLocal
from app.infrastructure.persistence.comparable_performance import (
    BuildComparablePerformanceEvidence,
    select_comparison_population,
    select_performance_candidates,
    select_performance_value,
)
from app.infrastructure.persistence.content_performance_associations import (
    BuildContentPerformanceAssociation,
)
from app.infrastructure.persistence.content_representations import (
    select_current_representation,
)
from app.infrastructure.persistence.decision_context import (
    PerformanceInput,
    SqlAlchemyDecisionContextReadRepository,
    semantic_input_data,
)
from app.infrastructure.persistence.decisions import DecisionRow, SqlAlchemyDecisionRepository
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.social.models import SocialAccount

logger = logging.getLogger(__name__)


class DecisionRefresh(Base):
    __tablename__ = "decision_refreshes"
    __table_args__ = (
        UniqueConstraint("account_id", "input_fingerprint", name="decision_refresh_input_identity"),
        Index("decision_refresh_decision", "decision_id", unique=True),
        CheckConstraint(
            "status IN ('QUEUED','COMPLETED','ABSTAINED','FAILED_PERMANENT')",
            name="decision_refresh_status",
        ),
        CheckConstraint(
            "(decision_id IS NULL) = (status IN ('QUEUED','FAILED_PERMANENT'))",
            name="decision_refresh_result",
        ),
        CheckConstraint(
            "(context_json IS NULL) = (producer_json IS NULL)", name="decision_refresh_context"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    creator_id: Mapped[UUID] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"))
    account_id: Mapped[UUID] = mapped_column(ForeignKey("social_accounts.id", ondelete="CASCADE"))
    input_fingerprint: Mapped[str] = mapped_column(String(64))
    context_json: Mapped[str | None] = mapped_column(Text)
    producer_json: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32))
    decision_id: Mapped[UUID | None] = mapped_column(ForeignKey("decisions.decision_id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# Lateral LIMITs select current sources without materializing representation history.
# Metric identity covers all snapshots that can participate in Stage 10's unchanged
# windows. Stage 12A remains the authority for their effective availability.
_HORIZON_WINDOWS_SQL = ", ".join(
    f"(interval '{int(age.total_seconds())} seconds', "
    f"interval '{int((age + METRIC_HORIZON_TOLERANCES[horizon]).total_seconds())} seconds')"
    for horizon, age in METRIC_HORIZON_AGES.items()
)
_RAW_METRICS_SQL = ", ".join(f"('{metric.value}')" for metric in ComparableRawMetric)
_RAW_METRIC_NAMES_SQL = ", ".join(f"'{metric.value}'" for metric in ComparableRawMetric)
CURRENT_INPUT_SQL = f"""
SELECT c.id, c.published_at, c.created_at, c.platform, c.kind,
       a.id AS asset_id, a.source_revision, a.sha256, a.acquisition_state,

       COALESCE((SELECT jsonb_agg(s.id ORDER BY s.id)
         FROM (VALUES {_HORIZON_WINDOWS_SQL}) h(first_age, last_age)
         CROSS JOIN (VALUES {_RAW_METRICS_SQL}) m(name)
         CROSS JOIN LATERAL (
           SELECT s.id FROM metric_snapshots s WHERE s.content_item_id = c.id
             AND s.metric_name = m.name
             AND s.observed_at BETWEEN c.published_at + h.first_age
                                   AND c.published_at + h.last_age
           ORDER BY s.observed_at, s.id LIMIT 1
         ) s
       ), '[]'::jsonb) AS metrics
FROM content_items c
JOIN social_accounts account ON account.id = c.social_account_id
LEFT JOIN LATERAL (
 SELECT a.* FROM content_media_assets a
 WHERE a.content_item_id = c.id AND a.media_kind = 'video'
 ORDER BY a.created_at DESC, a.id DESC LIMIT 1
) a ON true
WHERE c.social_account_id = :account AND c.platform = account.platform
  AND c.kind = 'short_video' AND c.published_at IS NOT NULL
ORDER BY c.published_at, c.id
"""


async def current_inputs(
    session: AsyncSession, account_id: UUID
) -> tuple[str, list[dict[str, object]]]:
    if not await automatic_scope_supported(session, account_id):
        return sha256(f"unsupported-automatic-scope:{account_id}".encode()).hexdigest(), []
    rows = [
        dict(row)
        for row in (
            await session.execute(text(CURRENT_INPUT_SQL), {"account": account_id})
        ).mappings()
    ]
    for fact in rows:
        _, representation = await select_current_representation(session, cast(UUID, fact["id"]))
        fact["representation_id"] = representation.id if representation else None
        fact["representation_input"] = representation.input_sha256 if representation else None
        fact["representation_available_at"] = (
            representation.available_at if representation else None
        )
    # Stream immutable IDs, never semantic/label history bodies or an unbounded
    # ID array. The selected representation set is admitted at <= 50 contents.
    rep_ids = tuple(
        cast(UUID, row["representation_id"]) for row in rows if row["representation_id"]
    )
    for source, field in (
        (ContentSemanticAnnotation, "annotations"),
        (SemanticHumanLabel, "labels"),
    ):
        digests = {identity: sha256() for identity in rep_ids}
        if rep_ids:
            result = await session.stream(
                select(source.representation_id, source.id)
                .where(source.representation_id.in_(rep_ids))
                .order_by(source.representation_id, source.id)
            )
            async for rep_id, identity in result:
                digests[rep_id].update(identity.bytes)
        for fact in rows:
            identity = fact["representation_id"]
            fact[field] = digests[cast(UUID, identity)].hexdigest() if identity else None
    # The publication race fence also covers later coherent derived-metric events,
    # which need not change an independently selected earliest raw observation.
    # This hash is NOT the completed replay identity; irrelevant observations still
    # converge through the shared selected-context fingerprint without inference.
    metric_digests = {cast(UUID, row["id"]): sha256() for row in rows}
    metric_sources = await session.stream(
        text(f"""
        SELECT c.id, s.id FROM content_items c JOIN metric_snapshots s ON s.content_item_id = c.id
        WHERE c.social_account_id = :account AND c.kind = 'short_video'
          AND s.metric_name IN ({_RAW_METRIC_NAMES_SQL})
          AND EXISTS (SELECT 1 FROM (VALUES {_HORIZON_WINDOWS_SQL}) h(first_age, last_age)
            WHERE s.observed_at BETWEEN c.published_at + h.first_age
                                   AND c.published_at + h.last_age)
        ORDER BY c.id, s.id
    """),
        {"account": account_id},
    )
    async for content_id, snapshot_id in metric_sources:
        if content_id in metric_digests:
            metric_digests[content_id].update(snapshot_id.bytes)
    for fact in rows:
        fact["metric_sources"] = metric_digests[cast(UUID, fact["id"])].hexdigest()
    # Canonical IDs, publication metadata, and mutable source revision/status only;
    # no text, current clock, media URL, or ingestion payload affects this identity.
    normalized = [
        {
            key: str(value) if isinstance(value, (UUID, datetime)) else value
            for key, value in row.items()
        }
        for row in rows
    ]
    fingerprint = sha256(
        canonical_bytes(
            {
                "policy": "automatic-decision-refresh-v1",
                "account": str(account_id),
                "facts": normalized,
            }
        )
    ).hexdigest()
    return fingerprint, rows


async def automatic_scope_supported(session: AsyncSession, account_id: UUID) -> bool:
    # Probe at most 51 IDs with the existing account index. Refuse the entire
    # scope rather than silently changing Stage 10's all-history cohort.
    ids = (
        await session.scalars(
            select(ContentItem.id)
            .where(
                ContentItem.social_account_id == account_id,
                ContentItem.kind == "short_video",
            )
            .limit(AUTOMATIC_CONTENT_LIMIT + 1)
        )
    ).all()
    return len(ids) <= AUTOMATIC_CONTENT_LIMIT


async def ensure_current_decision_refresh(
    session: AsyncSession, content_item_id: UUID, *, only_if_changed: bool = False
) -> RefreshResult:
    """Caller-owned fact transaction. One reusable durable intent per account.

    Resetting the claim token fences an acknowledgement if new facts commit while
    a worker is running, including the gap after result commit and before ack.
    """
    account_id = await session.scalar(
        select(ContentItem.social_account_id).where(ContentItem.id == content_item_id)
    )
    if account_id is None:
        return RefreshResult(RefreshStatus.NOT_READY)
    return await ensure_account_decision_refresh(
        session, account_id, only_if_changed=only_if_changed
    )


async def ensure_account_decision_refresh(
    session: AsyncSession, account_id: UUID, *, only_if_changed: bool = False
) -> RefreshResult:
    # Serialize identity maintenance with canonical writes and worker preparation.
    await session.execute(
        text("SELECT id FROM social_accounts WHERE id = :account FOR UPDATE"),
        {"account": account_id},
    )
    now = await session.scalar(text("SELECT clock_timestamp()"))
    assert isinstance(now, datetime)
    plan = await currentness_plan(session, account_id, now)
    key = f"decision-refresh:{account_id}"
    existing = await session.scalar(
        select(OutboxEvent)
        .where(
            OutboxEvent.event_type == DECISION_REFRESH_REQUESTED,
            OutboxEvent.deduplication_key == key,
        )
        .with_for_update()
    )
    if existing is not None and existing.payload.get("currentness") == plan and only_if_changed:
        return RefreshResult(RefreshStatus.NO_CHANGE)
    payload = {
        **(existing.payload if existing else {}),
        "account_id": str(account_id),
        "currentness": plan,
    }
    await session.execute(
        insert(OutboxEvent)
        .values(
            event_type=DECISION_REFRESH_REQUESTED,
            aggregate_id=account_id,
            payload=payload,
            deduplication_key=key,
        )
        .on_conflict_do_update(
            index_elements=[OutboxEvent.event_type, OutboxEvent.deduplication_key],
            index_where=text("event_type = 'decision.refresh.requested'"),
            set_={
                "payload": payload,
                "dispatched_at": None,
                "claim_token": None,
                "claimed_until": None,
                "available_at": func.clock_timestamp(),
                "last_error": None,
            },
        )
    )
    logger.info("decision_refresh_queued", extra={"account_id": str(account_id)})
    return RefreshResult(RefreshStatus.QUEUED)


ACTIVE_EXPERIMENT_SQL = """
        SELECT EXISTS (
          SELECT 1 FROM decision_dispositions d
          LEFT JOIN decision_executions e ON e.decision_id = d.decision_id
          WHERE d.creator_id = CAST(:creator AS uuid)
            AND d.social_account_id = CAST(:account AS uuid)
            AND d.status = 'accepted'
            AND d.decision_status IN ('weak_evidence_experiment', 'personalized_experiment')
            AND NOT EXISTS (SELECT 1 FROM decision_execution_deviations v
                            WHERE v.execution_id = e.id)
            AND NOT EXISTS (SELECT 1 FROM decision_outcome_evaluations o
                            WHERE o.execution_id = e.id AND o.status = 'evaluated')
        )
    """

DECISION_PREPARING_SQL = f"""
SELECT EXISTS (
  SELECT 1 FROM outbox_events
  WHERE event_type = 'decision.refresh.requested'
    AND deduplication_key = 'decision-refresh:' || CAST(CAST(:account AS uuid) AS text)
    AND dispatched_at IS NULL AND available_at < TIMESTAMPTZ '9999-01-01'
    AND (last_error IS DISTINCT FROM 'scheduled:availability' OR available_at <= clock_timestamp())
) AND NOT ({ACTIVE_EXPERIMENT_SQL})
"""


async def active_experiment(
    session: AsyncSession, creator_id: UUID, account_id: UUID, *, decision_id: UUID | None = None
) -> bool:
    """An accepted plan remains active through missing/partial observations."""
    return bool(
        await session.scalar(
            text(
                ACTIVE_EXPERIMENT_SQL.replace(
                    "AND d.status = 'accepted'",
                    "AND d.status = 'accepted' AND (CAST(:decision AS uuid) IS NULL "
                    "OR d.decision_id = CAST(:decision AS uuid))",
                )
            ),
            {"creator": creator_id, "account": account_id, "decision": decision_id},
        )
    )


@asynccontextmanager
async def creator_serialization(sessions: async_sessionmaker[AsyncSession], creator_id: UUID):
    # Session advisory lock on an AUTOCOMMIT connection: no database transaction
    # spans analytics, provider resolution, or inference. Process loss releases it.
    engine = cast(AsyncEngine, sessions.kw["bind"])
    key = int.from_bytes(
        sha256(f"decision-refresh:{creator_id}".encode()).digest()[:8], "big", signed=True
    )
    async with engine.connect() as connection:
        connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
        locked = await connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
        if not locked:
            raise DecisionRefreshBusy("creator refresh already running")
        try:
            yield
        finally:
            await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})


def selected_input_data(context: DecisionContextV1) -> dict[str, object]:
    """Effective as-of identity: selected inputs, not continuously aging clock fields.

    Exact cutoff/context bytes remain pinned in the refresh row. Availability
    boundaries change this identity when the shared selector changes inputs.
    Diagnostic exclusions and omitted rows do not cause inference churn.
    """
    return semantic_input_data(context.model_dump(mode="json"))


def selected_input_fingerprint(context: DecisionContextV1, producer: Producer) -> str:
    return sha256(
        canonical_bytes(
            {
                "policy": "automatic-decision-refresh-v2",
                "selected": selected_input_data(context),
                "producer": producer.model_dump(mode="json"),
            }
        )
    ).hexdigest()


NEXT_AVAILABILITY_SQL = """
WITH contents AS MATERIALIZED (
 SELECT id, published_at, created_at FROM content_items WHERE social_account_id = :account
   AND kind = 'short_video'
), assets AS MATERIALIZED (
 SELECT a.id, a.updated_at FROM content_media_assets a JOIN contents c ON c.id = a.content_item_id
), representations AS MATERIALIZED (
 SELECT r.id, r.available_at FROM content_representations r JOIN assets a ON a.id = r.media_asset_id
), boundaries AS (
 SELECT published_at AS t FROM contents UNION ALL SELECT created_at FROM contents
 UNION ALL SELECT updated_at FROM assets UNION ALL SELECT available_at FROM representations
 UNION ALL SELECT greatest(s.observed_at, s.fetched_at, s.metric_available_at)
   FROM metric_snapshots s JOIN contents c ON c.id = s.content_item_id
 UNION ALL SELECT e.available_at FROM comparable_performance_evidence e
   WHERE e.social_account_id = :account AND e.is_frozen
 UNION ALL SELECT a.available_at FROM content_performance_associations a
   WHERE a.social_account_id = :account AND a.is_frozen
 UNION ALL SELECT a.available_at FROM content_semantic_annotations a
   JOIN representations r ON r.id = a.representation_id
 UNION ALL SELECT l.created_at FROM semantic_human_labels l
   JOIN representations r ON r.id = l.representation_id
)
SELECT DISTINCT t FROM boundaries WHERE t > :cutoff ORDER BY t
"""


async def currentness_identity(session: AsyncSession, account_id: UUID, cutoff: datetime) -> str:
    account = await session.get(SocialAccount, account_id)
    if account is None or not await automatic_scope_supported(session, account_id):
        return sha256(f"unsupported:{account_id}".encode()).hexdigest()
    selection = await SqlAlchemyDecisionContextReadRepository(session=session).select_inputs(
        creator_id=account.creator_id, social_account_id=account_id, decision_at=cutoff
    )
    # Stage 10 selects observations retrospectively, independently of availability.
    # Reuse that selector for raw and coherent derived inputs; availability only
    # controls when these exact selected sources can enter automatic preparation.
    items = tuple(
        (
            await session.scalars(
                select(ContentItem).where(
                    ContentItem.social_account_id == account_id,
                    ContentItem.kind == "short_video",
                    ContentItem.platform == account.platform,
                    ContentItem.published_at <= cutoff,
                    ContentItem.created_at <= cutoff,
                )
            )
        ).all()
    )
    metrics: list[PerformanceInput] = []
    if items:
        for metric in (*ComparableRawMetric, *SUPPORTED_DERIVED_METRICS):
            for horizon in MetricHorizon:
                candidates = await select_performance_candidates(
                    session,
                    account_id=account_id,
                    platform=account.platform,
                    content_kind="short_video",
                    cutoff_published_at=max(cast(datetime, item.published_at) for item in items),
                    metric=metric,
                    horizon=horizon,
                )
                by_id = {row.id: row for _, row in candidates}
                observations = tuple(
                    MetricSnapshotObservation(
                        row.id,
                        row.content_item_id,
                        row.metric_name,
                        row.metric_value,
                        row.observed_at,
                    )
                    for _, row in candidates
                )
                selected_values = {
                    item.id: value
                    for item in items
                    if (value := select_performance_value(item, metric, horizon, observations))
                    is not None
                }
                represented = {
                    content.ref.id
                    for content in selection.fields["recent_content"]
                    if content.representation_ref is not None
                }
                for item in items:
                    if item.id not in represented or item.id not in selected_values:
                        continue
                    value = selected_values[item.id]
                    population = select_comparison_population(item, items, selected_values)
                    if len(population) < MINIMUM_POPULATION:
                        continue
                    ids = [
                        source.selected_snapshot_id
                        for member in (value, *(member.observation for member in population))
                        for source in member.sources
                    ]
                    sources = [by_id[identity] for identity in ids]
                    if all(
                        source.metric_available_at is not None
                        and max(source.observed_at, source.fetched_at, source.metric_available_at)
                        <= cutoff
                        for source in sources
                    ):
                        rep = next(
                            content.representation_ref
                            for content in selection.fields["recent_content"]
                            if content.ref.id == item.id
                        )
                        assert rep is not None
                        fingerprint = evidence_fingerprint(
                            target=value,
                            members=population,
                            creator_id=account.creator_id,
                            social_account_id=account_id,
                            provider=account.platform.value,
                            content_kind="short_video",
                            metric_name=metric.value,
                            horizon=horizon,
                            representation_id=rep.id,
                        )
                        metrics.append(
                            PerformanceInput(
                                evidence_id(fingerprint),
                                item.id,
                                cast(datetime, item.published_at),
                                metric.value,
                                horizon.value,
                                max(
                                    max(
                                        source.observed_at,
                                        source.fetched_at,
                                        cast(datetime, source.metric_available_at),
                                        source.created_at,
                                    )
                                    for source in sources
                                ),
                            )
                        )
    return sha256(canonical_bytes(selection.semantic_data(metrics))).hexdigest()


async def currentness_plan(
    session: AsyncSession, account_id: UUID, cutoff: datetime
) -> dict[str, object]:
    identity = await currentness_identity(session, account_id, cutoff)
    sources = [
        dict(row)
        for row in (
            await session.execute(
                text("""
        SELECT CAST(c.id AS text) AS content_id, CAST(a.id AS text) AS asset_id,
               CAST(a.source_revision AS text) AS revision, a.sha256, a.acquisition_state AS state
        FROM content_items c
        LEFT JOIN LATERAL (
          SELECT id, source_revision, sha256, acquisition_state FROM content_media_assets
          WHERE content_item_id = c.id AND media_kind = 'video'
          ORDER BY created_at DESC, id DESC LIMIT 1
        ) a ON true
        WHERE c.social_account_id = :account AND c.kind = 'short_video'
        ORDER BY c.id LIMIT 51
    """),
                {"account": account_id},
            )
        ).mappings()
    ]
    boundaries = await session.stream_scalars(
        text(NEXT_AVAILABILITY_SQL), {"account": account_id, "cutoff": cutoff}
    )
    async for boundary in boundaries:
        if await currentness_identity(session, account_id, boundary) != identity:
            return {
                "identity": identity,
                "next_available_at": boundary.isoformat(),
                "sources": sources,
            }
    return {"identity": identity, "next_available_at": None, "sources": sources}


async def next_availability(
    session: AsyncSession, account_id: UUID, cutoff: datetime
) -> datetime | None:
    plan = await currentness_plan(session, account_id, cutoff)
    boundary = cast(str | None, plan["next_available_at"])
    return datetime.fromisoformat(boundary) if boundary else None


class PrepareCurrentDecisionRefresh:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        producer: Producer,
        *,
        cutoff: datetime | None = None,
    ) -> None:
        self.sessions = sessions
        self.producer = producer
        self.cutoff = cutoff
        self.refresh_id: UUID | None = None
        self.source_fingerprint: str | None = None
        self.next_available_at: datetime | None = None

    async def prepare(self, account_id: UUID) -> DecisionContextV1 | RefreshResult:
        async with self.sessions() as session:
            account = await session.get(SocialAccount, account_id)
            if account is None:
                return RefreshResult(RefreshStatus.NOT_READY)
            creator_id, provider = account.creator_id, account.platform.value
            if not await automatic_scope_supported(session, account_id):
                return RefreshResult(
                    RefreshStatus.NOT_READY, readiness=RefreshReadiness.ACCOUNT_SCOPE_TOO_LARGE
                )
            self.source_fingerprint, facts = await current_inputs(session, account_id)
            represented = [row for row in facts if row["representation_id"] is not None]
            if not represented:
                return RefreshResult(
                    RefreshStatus.NOT_READY, readiness=RefreshReadiness.NO_CURRENT_REPRESENTATION
                )
        # Retrospective builders preserve their own existing policies. The shared
        # Stage 12 selector below controls current-context availability and inclusion.
        for fact in represented:
            for metric in (*ComparableRawMetric, *SUPPORTED_DERIVED_METRICS):
                for horizon in MetricHorizon:
                    await BuildComparablePerformanceEvidence(self.sessions).execute(
                        creator_id=creator_id,
                        content_item_id=cast(UUID, fact["id"]),
                        representation_id=cast(UUID, fact["representation_id"]),
                        metric=metric,
                        horizon=horizon,
                    )
        # Pin one cutoff for every Stage 12 selection in this preparation attempt.
        if self.cutoff is None:
            async with self.sessions() as session:
                self.cutoff = await session.scalar(text("SELECT clock_timestamp()"))
        assert isinstance(self.cutoff, datetime)
        representation_ids = [cast(UUID, row["representation_id"]) for row in represented]
        preliminary = await SqlAlchemyDecisionContextReadRepository(self.sessions).read_context(
            creator_id=creator_id, social_account_id=account_id, decision_at=self.cutoff
        )
        selected_producer = preliminary.evidence_quality.semantic_producer
        semantic = SemanticProducer(**selected_producer.model_dump()) if selected_producer else None
        if semantic is not None:
            association_builder = BuildContentPerformanceAssociation(
                self.sessions, representation_ids=tuple(representation_ids)
            )
            for metric in (*ComparableRawMetric, *SUPPORTED_DERIVED_METRICS):
                for horizon in MetricHorizon:
                    for feature in SemanticFeature:
                        await association_builder.execute(
                            AssociationAnalysisDefinitionV1(
                                creator_id=creator_id,
                                social_account_id=account_id,
                                provider=provider,
                                content_kind="short_video",
                                semantic_producer=semantic,
                                feature=feature,
                                metric_name=metric.value,
                                metric_unit="ratio"
                                if metric in SUPPORTED_DERIVED_METRICS
                                else "milliseconds"
                                if metric == ComparableRawMetric.WATCH_TIME_AVERAGE_MS
                                else "count",
                                horizon=horizon.value,
                                analysis_cutoff_published_at=max(
                                    cast(datetime, row["published_at"]) for row in facts
                                ),
                            )
                        )
        context = await SqlAlchemyDecisionContextReadRepository(self.sessions).read_context(
            creator_id=creator_id, social_account_id=account_id, decision_at=self.cutoff
        )
        fingerprint = selected_input_fingerprint(context, self.producer)
        self.refresh_id = uuid5(NAMESPACE_URL, f"decision-refresh-v2:{creator_id}:{fingerprint}")
        async with self.sessions.begin() as session:
            current, _ = await current_inputs(session, account_id)
            if current != self.source_fingerprint:
                raise StaleDecisionRefresh("facts changed during preparation")
            await ensure_account_decision_refresh(session, account_id, only_if_changed=True)
            currentness = await currentness_identity(session, account_id, self.cutoff)
            self.next_available_at = await next_availability(session, account_id, self.cutoff)
            # Bind this persisted current-input identity to the exact immutable
            # selected lineage. A no-inference replay may validate a new source
            # identity without mutating the completed refresh row.
            intent = await session.scalar(
                select(OutboxEvent)
                .where(
                    OutboxEvent.event_type == DECISION_REFRESH_REQUESTED,
                    OutboxEvent.deduplication_key == f"decision-refresh:{account_id}",
                )
                .with_for_update()
            )
            assert intent is not None
            intent.payload = {
                **intent.payload,
                "validated_identity": currentness,
                "validated_input": fingerprint,
            }
            if self.next_available_at is not None and self.next_available_at <= datetime.now(UTC):
                return RefreshResult(
                    RefreshStatus.NOT_READY,
                    readiness=RefreshReadiness.AVAILABILITY_TRANSITION,
                    next_available_at=self.next_available_at,
                )
            row = await session.get(DecisionRefresh, self.refresh_id, with_for_update=True)
            if row is not None:
                if row.decision_id is not None:
                    return RefreshResult(
                        RefreshStatus.NO_CHANGE,
                        row.decision_id,
                        next_available_at=self.next_available_at,
                    )
                if row.status == RefreshStatus.FAILED_PERMANENT:
                    raise InvalidDecisionRefresh("input is parked")
                assert row.context_json is not None
                context = DecisionContextV1.model_validate_json(row.context_json)
            else:
                row = DecisionRefresh(
                    id=self.refresh_id,
                    creator_id=creator_id,
                    account_id=account_id,
                    input_fingerprint=fingerprint,
                    status=RefreshStatus.QUEUED,
                    context_json=context.canonical_json().decode(),
                    producer_json=self.producer.model_dump_json(),
                )
                session.add(row)
            existing = await session.scalar(
                select(DecisionRow)
                .where(
                    DecisionRow.creator_id == creator_id,
                    DecisionRow.social_account_id == account_id,
                    DecisionRow.context_fingerprint == context.context_fingerprint,
                    DecisionRow.producer_json == self.producer.model_dump_json(),
                )
                .order_by(DecisionRow.available_at.desc(), DecisionRow.decision_id.desc())
                .limit(1)
            )
            if existing is not None:
                row.decision_id = existing.decision_id
                row.status = (
                    RefreshStatus.ABSTAINED
                    if existing.status == "abstain"
                    else RefreshStatus.COMPLETED
                )
                return RefreshResult(
                    RefreshStatus.NO_CHANGE,
                    existing.decision_id,
                    next_available_at=self.next_available_at,
                )
        return context


class PublishAutomaticDecision:
    def __init__(self, preparation: PrepareCurrentDecisionRefresh) -> None:
        self.preparation = preparation

    async def insert(self, decision: DecisionInsertV1) -> DecisionV1:
        refresh_id = self.preparation.refresh_id
        assert refresh_id is not None
        async with self.preparation.sessions.begin() as session:
            await session.execute(
                text("SELECT id FROM creators WHERE id = :id FOR UPDATE"),
                {"id": decision.creator_id},
            )
            if await active_experiment(session, decision.creator_id, decision.social_account_id):
                raise StaleDecisionRefresh("accepted experiment became active")
            row = await session.get(DecisionRefresh, refresh_id, with_for_update=True)
            assert row is not None
            current, _ = await current_inputs(session, row.account_id)
            if current != self.preparation.source_fingerprint:
                raise StaleDecisionRefresh("facts changed during inference")
            # Read-only publication fence; it does not replace the pinned inference cutoff.
            selected = await SqlAlchemyDecisionContextReadRepository(
                self.preparation.sessions
            ).read_context(
                creator_id=decision.creator_id,
                social_account_id=decision.social_account_id,
                decision_at=datetime.now(UTC),
            )
            if selected_input_fingerprint(selected, decision.producer) != row.input_fingerprint:
                raise StaleDecisionRefresh("selected inputs changed during inference")
            identity = uuid5(NAMESPACE_URL, f"automatic-decision-v1:{refresh_id}")
            # Same transaction for immutable Decision and automatic lineage link.
            result = await SqlAlchemyDecisionRepository(
                self.preparation.sessions
            ).insert_in_session(session, decision.model_copy(update={"decision_id": identity}))
            row.decision_id = result.decision_id
            row.status = (
                RefreshStatus.ABSTAINED
                if result.output.status.value == "abstain"
                else RefreshStatus.COMPLETED
            )
        return result


class DispatchDecisionRefresh:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession] = SessionLocal,
        provider: DecisionProvider | None = None,
    ) -> None:
        self.sessions = sessions
        self.provider = provider

    async def start(self, data: DecisionRefreshInput) -> RefreshResult:
        from app.config import get_settings

        if get_settings().real_user_pilot_enabled:
            # Pilot ideation is explicit. Never infer over Instagram-derived data
            # automatically or silently fall back to an external model.
            return RefreshResult(RefreshStatus.NOT_READY)
        async with self.sessions() as session:
            creator_id = await session.scalar(
                select(SocialAccount.creator_id).where(SocialAccount.id == data.account_id)
            )
        if creator_id is None:
            return RefreshResult(RefreshStatus.NOT_READY)
        async with creator_serialization(self.sessions, creator_id):
            # Resolve provenance only after canonical readiness/experiment checks.
            async with self.sessions() as session:
                if not await automatic_scope_supported(session, data.account_id):
                    logger.info(
                        "decision_refresh_not_ready",
                        extra={
                            "account_id": str(data.account_id),
                            "category": "account_scope_too_large",
                        },
                    )
                    return RefreshResult(
                        RefreshStatus.NOT_READY, readiness=RefreshReadiness.ACCOUNT_SCOPE_TOO_LARGE
                    )
                if await active_experiment(session, creator_id, data.account_id):
                    return RefreshResult(
                        RefreshStatus.NOT_READY, readiness=RefreshReadiness.ACTIVE_EXPERIMENT
                    )
                _, facts = await current_inputs(session, data.account_id)
                if not any(row["representation_id"] for row in facts):
                    return RefreshResult(RefreshStatus.NOT_READY)
            if self.provider is None:
                from app.config import get_settings
                from app.infrastructure.ollama_decisions import OllamaDecisionProvider

                provider = await OllamaDecisionProvider.from_local_runtime(get_settings())
            else:
                provider = self.provider
            preparation = PrepareCurrentDecisionRefresh(self.sessions, provider.producer)
            logger.info("decision_refresh_started", extra={"account_id": str(data.account_id)})
            try:
                result = await RefreshCurrentDecision(
                    preparation, provider, PublishAutomaticDecision(preparation)
                ).execute(data.account_id)
            except (DecisionGenerationError, ValueError) as error:
                async with self.sessions.begin() as session:
                    if preparation.refresh_id is not None:
                        row = await session.get(
                            DecisionRefresh, preparation.refresh_id, with_for_update=True
                        )
                        if row is not None:
                            row.status = RefreshStatus.FAILED_PERMANENT
                logger.warning(
                    "decision_refresh_failed",
                    extra={
                        "category": "invalid_output_or_context",
                        "account_id": str(data.account_id),
                    },
                )
                raise InvalidDecisionRefresh(
                    "invalid canonical context or Decision output",
                    next_available_at=preparation.next_available_at,
                ) from error
            except Exception:
                logger.warning(
                    "decision_refresh_failed",
                    extra={"category": "transient", "account_id": str(data.account_id)},
                )
                raise
            event = (
                "decision_refresh_abstained"
                if result.status == RefreshStatus.ABSTAINED
                else "decision_refresh_no_change"
                if result.status == RefreshStatus.NO_CHANGE
                else "decision_refresh_completed"
            )
            logger.info(
                event, extra={"account_id": str(data.account_id), "status": result.status.value}
            )
            return replace(result, next_available_at=preparation.next_available_at)
