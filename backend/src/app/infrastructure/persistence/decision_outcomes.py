"""Short, explicit transactions for Decision experiment lineage and observations."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analytics.metric_horizons import (
    METRIC_HORIZON_AGES,
    MetricHorizon,
    MetricSnapshotObservation,
    select_metric_horizon,
)
from app.decision.decision import DecisionOutputV1, DecisionStatus
from app.decision.outcome import (
    EVALUATION_POLICY,
    MEASUREMENT_POLICY,
    PLAN_POLICY,
    DecisionDisposition,
    DecisionExecution,
    DecisionOutcomeEvaluation,
    Direction,
    DispositionStatus,
    OutcomeStatus,
    PlannedTrial,
    ProtocolStatus,
    TrialCondition,
    TrialOutcome,
    comparison,
    fingerprint,
    plan_conditions,
)
from app.infrastructure.database import SessionLocal


class DecisionOutcomeError(ValueError):
    pass


def _aware(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise DecisionOutcomeError("evaluation_at must be timezone-aware")


async def _decision(session: AsyncSession, decision_id: UUID):
    row = (
        (
            await session.execute(
                text(
                    "SELECT decision_id, creator_id, social_account_id, status, "
                    "output_json, available_at "
                    "FROM decisions WHERE decision_id = :id"
                ),
                {"id": decision_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise DecisionOutcomeError("Decision not found")
    return row


class DecisionOutcomeService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._sessions = sessions

    async def record_disposition(
        self,
        decision_id: UUID,
        creator_id: UUID,
        social_account_id: UUID,
        status: DispositionStatus,
        reason: str | None = None,
    ) -> DecisionDisposition:
        status = DispositionStatus(status)
        if reason is not None and len(reason) > 500:
            raise DecisionOutcomeError("reason exceeds 500 characters")
        async with self._sessions.begin() as session:
            await session.execute(
                text("SELECT id FROM creators WHERE id = :id FOR UPDATE"),
                {"id": creator_id},
            )
            await session.execute(
                text("SELECT decision_id FROM decisions WHERE decision_id = :id FOR UPDATE"),
                {"id": decision_id},
            )
            decision = await _decision(session, decision_id)
            if (decision.creator_id, decision.social_account_id) != (creator_id, social_account_id):
                raise DecisionOutcomeError("Decision scope mismatch")
            existing = (
                (
                    await session.execute(
                        text(
                            "SELECT * FROM decision_dispositions WHERE decision_id = :id FOR UPDATE"
                        ),
                        {"id": decision_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None:
                if existing.status != status.value or existing.reason != reason:
                    raise DecisionOutcomeError("terminal disposition already recorded")
                row = existing
            else:
                row = (
                    (
                        await session.execute(
                            text("""
                    INSERT INTO decision_dispositions
                    (id, decision_id, creator_id, social_account_id,
                     status, decision_status, reason)
                    VALUES (:id, :decision_id, :creator_id, :account_id,
                            :status, :decision_status, :reason)
                    RETURNING *
                """),
                            dict(
                                id=uuid4(),
                                decision_id=decision_id,
                                creator_id=creator_id,
                                account_id=social_account_id,
                                status=status.value,
                                decision_status=decision.status,
                                reason=reason,
                            ),
                        )
                    )
                    .mappings()
                    .one()
                )
            if row.available_at < decision.available_at:
                raise DecisionOutcomeError("disposition precedes Decision availability")
            return DecisionDisposition(
                disposition_id=row.id,
                decision_id=decision_id,
                creator_id=creator_id,
                social_account_id=social_account_id,
                status=row.status,
                decision_status=row.decision_status,
                reason=row.reason,
                available_at=row.available_at,
            )

    async def create_execution(
        self, decision_id: UUID, creator_id: UUID, social_account_id: UUID
    ) -> DecisionExecution:
        async with self._sessions.begin() as session:
            # Creator precedes Decision, including implicit Creator FK locks on
            # execution inserts. This also matches automatic publication.
            await session.execute(
                text("SELECT id FROM creators WHERE id = :id FOR UPDATE"),
                {"id": creator_id},
            )
            await session.execute(
                text("SELECT decision_id FROM decisions WHERE decision_id = :id FOR UPDATE"),
                {"id": decision_id},
            )
            decision = await _decision(session, decision_id)
            if (decision.creator_id, decision.social_account_id) != (creator_id, social_account_id):
                raise DecisionOutcomeError("Decision scope mismatch")
            if decision.status not in (
                DecisionStatus.WEAK_EVIDENCE_EXPERIMENT.value,
                DecisionStatus.PERSONALIZED_EXPERIMENT.value,
            ):
                raise DecisionOutcomeError("only experiment Decisions can be executed")
            disposition = (
                (
                    await session.execute(
                        text(
                            "SELECT * FROM decision_dispositions WHERE decision_id = :id FOR UPDATE"
                        ),
                        {"id": decision_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if disposition is None or disposition.status != DispositionStatus.ACCEPTED.value:
                raise DecisionOutcomeError("accepted disposition required")
            output = DecisionOutputV1.model_validate_json(decision.output_json)
            experiment = output.experiment_proposal
            assert experiment is not None
            conditions = plan_conditions(experiment.trial_count)
            plan_fingerprint = fingerprint(
                [
                    str(decision_id),
                    experiment.variable.value,
                    experiment.control_condition.value,
                    experiment.treatment_condition.value,
                    experiment.success_measure.metric,
                    experiment.success_measure.horizon,
                    PLAN_POLICY,
                    [condition.value for condition in conditions],
                ]
            )
            row = (
                (
                    await session.execute(
                        text("SELECT * FROM decision_executions WHERE decision_id = :id"),
                        {"id": decision_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                row = (
                    (
                        await session.execute(
                            text("""
                    INSERT INTO decision_executions
                    (id, decision_id, disposition_id, creator_id, social_account_id, variable,
                     control_condition, treatment_condition, metric, horizon, trial_count,
                     plan_policy, fingerprint, protocol_status)
                    VALUES (:id, :decision_id, :disposition_id, :creator_id, :account_id,
                            :variable, :control, :treatment, :metric, :horizon, :trial_count,
                            :policy, :fingerprint, 'on_protocol') RETURNING *
                """),
                            dict(
                                id=uuid4(),
                                decision_id=decision_id,
                                disposition_id=disposition.id,
                                creator_id=creator_id,
                                account_id=social_account_id,
                                variable=experiment.variable.value,
                                control=experiment.control_condition.value,
                                treatment=experiment.treatment_condition.value,
                                metric=experiment.success_measure.metric,
                                horizon=experiment.success_measure.horizon,
                                trial_count=experiment.trial_count,
                                policy=PLAN_POLICY,
                                fingerprint=plan_fingerprint,
                            ),
                        )
                    )
                    .mappings()
                    .one()
                )
                if row.available_at < max(decision.available_at, disposition.available_at):
                    raise DecisionOutcomeError("execution precedes Decision/disposition")
                for number, condition in enumerate(conditions, 1):
                    presence = (
                        experiment.control_condition
                        if condition == TrialCondition.CONTROL
                        else experiment.treatment_condition
                    )
                    await session.execute(
                        text("""
                        INSERT INTO decision_execution_trials
                        (id, execution_id, trial_number, condition, presence)
                        VALUES (:id, :execution_id, :number, :condition, :presence)
                    """),
                        dict(
                            id=uuid4(),
                            execution_id=row.id,
                            number=number,
                            condition=condition.value,
                            presence=presence.value,
                        ),
                    )
            if row.fingerprint != plan_fingerprint:
                raise DecisionOutcomeError("stored execution plan differs from Decision")
            trials = (
                (
                    await session.execute(
                        text(
                            "SELECT * FROM decision_execution_trials "
                            "WHERE execution_id = :id ORDER BY trial_number"
                        ),
                        {"id": row.id},
                    )
                )
                .mappings()
                .all()
            )
            return DecisionExecution(
                execution_id=row.id,
                decision_id=decision_id,
                creator_id=creator_id,
                social_account_id=social_account_id,
                variable=experiment.variable,
                control_condition=experiment.control_condition,
                treatment_condition=experiment.treatment_condition,
                metric=row.metric,
                horizon=row.horizon,
                trial_count=row.trial_count,
                plan_policy=row.plan_policy,
                fingerprint=row.fingerprint,
                protocol_status=row.protocol_status,
                available_at=row.available_at,
                trials=tuple(
                    PlannedTrial(
                        trial_id=t.id,
                        trial_number=t.trial_number,
                        condition=t.condition,
                        presence=t.presence,
                    )
                    for t in trials
                ),
            )

    async def link_published_trial(
        self,
        execution_id: UUID,
        trial_number: int,
        content_item_id: UUID,
        creator_id: UUID,
        social_account_id: UUID,
        content_brief_id: UUID | None = None,
    ) -> None:
        async with self._sessions.begin() as session:
            execution = (
                (
                    await session.execute(
                        text("SELECT * FROM decision_executions WHERE id = :id FOR UPDATE"),
                        {"id": execution_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if execution is None or (execution.creator_id, execution.social_account_id) != (
                creator_id,
                social_account_id,
            ):
                raise DecisionOutcomeError("execution scope mismatch")
            if execution.protocol_status != ProtocolStatus.ON_PROTOCOL.value:
                raise DecisionOutcomeError("execution is not on protocol")
            deviation = await session.scalar(
                text("SELECT status FROM decision_execution_deviations WHERE execution_id = :id"),
                {"id": execution_id},
            )
            if deviation is not None:
                raise DecisionOutcomeError("deviated execution cannot link normal trials")
            trial = (
                (
                    await session.execute(
                        text(
                            "SELECT * FROM decision_execution_trials "
                            "WHERE execution_id = :id AND trial_number = :number"
                        ),
                        {"id": execution_id, "number": trial_number},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if trial is None:
                raise DecisionOutcomeError("trial is outside Decision scope")
            content = (
                (
                    await session.execute(
                        text("""
                SELECT c.id, c.social_account_id, c.platform, c.kind, c.published_at,
                       a.creator_id, a.platform AS account_platform
                FROM content_items c JOIN social_accounts a ON a.id = c.social_account_id
                WHERE c.id = :id FOR UPDATE OF c
            """),
                        {"id": content_item_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                content is None
                or content.social_account_id != social_account_id
                or content.creator_id != creator_id
                or content.platform != content.account_platform
                or content.kind != "short_video"
                or content.published_at is None
            ):
                raise DecisionOutcomeError("published ContentItem scope/kind mismatch")
            if content.published_at < execution.available_at:
                raise DecisionOutcomeError("publication predates execution intent")
            database_time = await session.scalar(text("SELECT clock_timestamp()"))
            if content.published_at > database_time:
                raise DecisionOutcomeError("publication is in the future")
            if await session.scalar(
                text(
                    "SELECT id FROM content_briefs WHERE published_content_item_id = :id "
                    "AND source_decision_id IS NOT NULL"
                ),
                {"id": content_item_id},
            ):
                raise DecisionOutcomeError("content already linked to a generic draft")
            if content_brief_id is not None:
                brief = (
                    (
                        await session.execute(
                            text(
                                "SELECT creator_id, published_content_item_id, created_at, status "
                                "FROM content_briefs WHERE id = :id"
                            ),
                            {"id": content_brief_id},
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if (
                    brief is None
                    or brief.creator_id != creator_id
                    or brief.status != "published"
                    or brief.published_content_item_id != content_item_id
                    or not (execution.available_at <= brief.created_at <= content.published_at)
                ):
                    raise DecisionOutcomeError("ContentBrief linkage mismatch")
            existing = (
                (
                    await session.execute(
                        text("SELECT * FROM decision_trial_publications WHERE trial_id = :id"),
                        {"id": trial.id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None:
                if (
                    existing.content_item_id != content_item_id
                    or existing.content_brief_id != content_brief_id
                ):
                    raise DecisionOutcomeError("trial already linked")
                return
            consumed = await session.scalar(
                text(
                    "SELECT trial_id FROM decision_trial_publications WHERE content_item_id = :id"
                ),
                {"id": content_item_id},
            )
            if consumed is not None:
                raise DecisionOutcomeError("content already linked to another trial")
            linked = (
                await session.execute(
                    text("""
                INSERT INTO decision_trial_publications
                (trial_id, content_item_id, content_brief_id)
                VALUES (:trial_id, :content_id, :brief_id) RETURNING available_at
            """),
                    dict(trial_id=trial.id, content_id=content_item_id, brief_id=content_brief_id),
                )
            ).scalar_one()
            if linked < execution.available_at:
                raise DecisionOutcomeError("publication link precedes execution")

    async def record_deviation(
        self, execution_id: UUID, creator_id: UUID, status: ProtocolStatus, reason: str
    ) -> None:
        if (
            status not in (ProtocolStatus.DEVIATED, ProtocolStatus.ABANDONED)
            or not reason
            or len(reason) > 500
        ):
            raise DecisionOutcomeError("invalid deviation")
        async with self._sessions.begin() as session:
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT creator_id FROM decision_executions WHERE id = :id FOR UPDATE"
                        ),
                        {"id": execution_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None or row.creator_id != creator_id:
                raise DecisionOutcomeError("execution scope mismatch")
            existing = (
                (
                    await session.execute(
                        text(
                            "SELECT status, reason FROM decision_execution_deviations "
                            "WHERE execution_id = :id"
                        ),
                        {"id": execution_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None:
                if existing.status == status.value and existing.reason == reason:
                    return
                raise DecisionOutcomeError("execution deviation already recorded")
            await session.execute(
                text("""
                INSERT INTO decision_execution_deviations (execution_id, status, reason)
                VALUES (:id, :status, :reason)
            """),
                {"id": execution_id, "status": status.value, "reason": reason},
            )
            from app.infrastructure.persistence.decision_refresh import (
                ensure_account_decision_refresh,
            )

            account_id = await session.scalar(
                text("SELECT social_account_id FROM decision_executions WHERE id = :id"),
                {"id": execution_id},
            )
            await ensure_account_decision_refresh(session, account_id)

    async def evaluate(
        self, decision_id: UUID, evaluation_at: datetime
    ) -> DecisionOutcomeEvaluation:
        _aware(evaluation_at)
        async with self._sessions.begin() as session:
            database_time = await session.scalar(text("SELECT clock_timestamp()"))
            if evaluation_at > database_time:
                raise DecisionOutcomeError("evaluation_at is in the future")
            decision = await _decision(session, decision_id)
            if decision.available_at > evaluation_at:
                raise DecisionOutcomeError("Decision unavailable at evaluation_at")
            if decision.status not in (
                DecisionStatus.WEAK_EVIDENCE_EXPERIMENT.value,
                DecisionStatus.PERSONALIZED_EXPERIMENT.value,
            ):
                raise DecisionOutcomeError("Decision is not an experiment")
            # Evaluation inserts also acquire a Decision FK lock. Acquire its
            # ancestors before the execution row, as acceptance does.
            await session.execute(
                text("SELECT id FROM creators WHERE id = :id FOR UPDATE"),
                {"id": decision.creator_id},
            )
            await session.execute(
                text("SELECT decision_id FROM decisions WHERE decision_id = :id FOR UPDATE"),
                {"id": decision_id},
            )
            execution = (
                (
                    await session.execute(
                        text(
                            "SELECT * FROM decision_executions WHERE decision_id = :id FOR UPDATE"
                        ),
                        {"id": decision_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if execution is None or execution.available_at > evaluation_at:
                return self._pending(
                    decision_id, None, evaluation_at, OutcomeStatus.PENDING_EXECUTION
                )
            try:
                decision_output = DecisionOutputV1.model_validate_json(decision.output_json)
            except ValidationError as error:
                raise DecisionOutcomeError("stored Decision output is invalid") from error
            experiment = decision_output.experiment_proposal
            if decision_output.status.value != decision.status or experiment is None:
                raise DecisionOutcomeError("stored Decision experiment status mismatch")
            expected_plan_fingerprint = fingerprint(
                [
                    str(decision_id),
                    experiment.variable.value,
                    experiment.control_condition.value,
                    experiment.treatment_condition.value,
                    experiment.success_measure.metric,
                    experiment.success_measure.horizon,
                    PLAN_POLICY,
                    [condition.value for condition in plan_conditions(experiment.trial_count)],
                ]
            )
            disposition = (
                (
                    await session.execute(
                        text(
                            "SELECT creator_id, social_account_id, status, "
                            "decision_status, available_at FROM decision_dispositions "
                            "WHERE id = :id AND decision_id = :decision_id"
                        ),
                        {"id": execution.disposition_id, "decision_id": decision_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                disposition is None
                or disposition.status != DispositionStatus.ACCEPTED.value
                or disposition.decision_status != decision.status
                or (disposition.creator_id, disposition.social_account_id)
                != (decision.creator_id, decision.social_account_id)
                or not (
                    decision.available_at
                    <= disposition.available_at
                    <= execution.available_at
                    <= evaluation_at
                )
                or (execution.creator_id, execution.social_account_id)
                != (decision.creator_id, decision.social_account_id)
                or execution.variable != experiment.variable.value
                or execution.control_condition != experiment.control_condition.value
                or execution.treatment_condition != experiment.treatment_condition.value
                or execution.metric != experiment.success_measure.metric
                or execution.horizon != experiment.success_measure.horizon
                or execution.trial_count != experiment.trial_count
                or execution.plan_policy != PLAN_POLICY
                or execution.fingerprint != expected_plan_fingerprint
            ):
                raise DecisionOutcomeError("execution differs from Decision protocol")
            deviation = (
                (
                    await session.execute(
                        text(
                            "SELECT status, available_at FROM decision_execution_deviations "
                            "WHERE execution_id = :id"
                        ),
                        {"id": execution.id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            rows = (
                (
                    await session.execute(
                        text("""
                SELECT t.id AS trial_id, t.trial_number, t.condition, t.presence,
                       p.content_item_id, p.available_at AS link_available_at,
                       c.published_at, c.social_account_id, c.platform, c.kind,
                       a.creator_id, a.platform AS account_platform
                FROM decision_execution_trials t
                LEFT JOIN decision_trial_publications p ON p.trial_id = t.id
                LEFT JOIN content_items c ON c.id = p.content_item_id
                LEFT JOIN social_accounts a ON a.id = c.social_account_id
                WHERE t.execution_id = :id ORDER BY t.trial_number
            """),
                        {"id": execution.id},
                    )
                )
                .mappings()
                .all()
            )
            if len(rows) != execution.trial_count:
                raise DecisionOutcomeError("stored trial plan is incomplete")
            conditions = plan_conditions(execution.trial_count)
            for number, (row, condition) in enumerate(zip(rows, conditions, strict=True), 1):
                expected_presence = (
                    experiment.control_condition
                    if condition == TrialCondition.CONTROL
                    else experiment.treatment_condition
                )
                if (
                    row.trial_number != number
                    or row.condition != condition.value
                    or row.presence != expected_presence.value
                ):
                    raise DecisionOutcomeError("stored trial condition differs from Decision")
                if row.content_item_id is not None and (
                    row.social_account_id != execution.social_account_id
                    or row.creator_id != execution.creator_id
                    or row.platform != row.account_platform
                    or row.kind != "short_video"
                    or row.published_at is None
                    or row.published_at < execution.available_at
                    or row.link_available_at < execution.available_at
                ):
                    raise DecisionOutcomeError("published trial lineage mismatch")
            outcomes: list[TrialOutcome] = []
            missing = False
            pending = False
            unpublished = False
            horizon = MetricHorizon(execution.horizon)
            for row in rows:
                if (
                    row.content_item_id is None
                    or row.link_available_at > evaluation_at
                    or row.published_at > evaluation_at
                ):
                    unpublished = True
                    continue
                if (
                    row.published_at is None
                    or row.published_at + METRIC_HORIZON_AGES[horizon] > evaluation_at
                ):
                    pending = True
                    continue
                snapshots = (
                    (
                        await session.execute(
                            text("""
                    SELECT id, content_item_id, metric_name, metric_value, observed_at,
                           GREATEST(metric_available_at, fetched_at) AS effective_available_at
                    FROM metric_snapshots
                    WHERE content_item_id = :content_id AND metric_name = :metric
                      AND metric_available_at IS NOT NULL
                      AND observed_at <= :evaluation_at
                      AND GREATEST(metric_available_at, fetched_at) <= :evaluation_at
                """),
                            dict(
                                content_id=row.content_item_id,
                                metric=execution.metric,
                                evaluation_at=evaluation_at,
                            ),
                        )
                    )
                    .mappings()
                    .all()
                )
                selected = select_metric_horizon(
                    content_item_id=row.content_item_id,
                    published_at=row.published_at,
                    metric_name=execution.metric,
                    horizon=horizon,
                    observations=tuple(
                        MetricSnapshotObservation(
                            id=s.id,
                            content_item_id=s.content_item_id,
                            metric_name=s.metric_name,
                            metric_value=s.metric_value,
                            observed_at=s.observed_at,
                        )
                        for s in snapshots
                    ),
                )
                if selected is None:
                    missing = True
                    continue
                source = next(s for s in snapshots if s.id == selected.selected_snapshot_id)
                outcomes.append(
                    TrialOutcome(
                        trial_id=row.trial_id,
                        trial_number=row.trial_number,
                        content_id=row.content_item_id,
                        published_at=row.published_at,
                        condition=row.condition,
                        metric=execution.metric,
                        horizon=horizon,
                        snapshot_id=source.id,
                        observed_value=Decimal(source.metric_value),
                        observed_at=source.observed_at,
                        effective_available_at=source.effective_available_at,
                    )
                )
            if (
                execution.protocol_status != ProtocolStatus.ON_PROTOCOL.value
                or deviation is not None
                and deviation.available_at <= evaluation_at
            ):
                status = OutcomeStatus.NOT_EVALUABLE
            elif len(outcomes) == len(rows):
                status = OutcomeStatus.EVALUATED
            elif outcomes:
                status = OutcomeStatus.PARTIALLY_EVALUATED
            elif unpublished:
                status = OutcomeStatus.PENDING_PUBLICATION
            elif pending:
                status = OutcomeStatus.PENDING_MATURITY
            elif missing:
                status = OutcomeStatus.MISSING_OBSERVATION
            else:
                status = OutcomeStatus.PENDING_PUBLICATION
            aggregate = comparison(tuple(outcomes)) if status == OutcomeStatus.EVALUATED else None
            result = DecisionOutcomeEvaluation(
                evaluation_id=None,
                decision_id=decision_id,
                execution_id=execution.id,
                evaluation_at=evaluation_at,
                available_at=None,
                lifecycle_status=status,
                trial_outcomes=tuple(outcomes),
                control_median=aggregate[0] if aggregate else None,
                treatment_median=aggregate[1] if aggregate else None,
                difference=aggregate[2] if aggregate else None,
                ratio=aggregate[3] if aggregate else None,
                direction=aggregate[4] if aggregate else Direction.UNAVAILABLE,
                fingerprint=None,
            )
            if status in (OutcomeStatus.PENDING_PUBLICATION, OutcomeStatus.PENDING_MATURITY):
                return result
            identity = fingerprint(
                [
                    EVALUATION_POLICY,
                    str(decision_id),
                    str(execution.id),
                    evaluation_at.isoformat(),
                    execution.metric,
                    execution.horizon,
                    [
                        (
                            str(row.trial_id),
                            row.trial_number,
                            row.condition,
                            str(row.content_item_id)
                            if row.content_item_id is not None
                            and row.link_available_at <= evaluation_at
                            else None,
                            row.published_at.isoformat()
                            if row.content_item_id is not None
                            and row.link_available_at <= evaluation_at
                            else None,
                        )
                        for row in rows
                    ],
                    [
                        (
                            str(outcome.trial_id),
                            str(outcome.snapshot_id),
                            outcome.published_at.isoformat(),
                        )
                        for outcome in outcomes
                    ],
                    status.value,
                    MEASUREMENT_POLICY,
                ]
            )
            existing = (
                (
                    await session.execute(
                        text(
                            "SELECT id, payload_json, available_at "
                            "FROM decision_outcome_evaluations "
                            "WHERE fingerprint = :fingerprint"
                        ),
                        {"fingerprint": identity},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None:
                return DecisionOutcomeEvaluation.model_validate_json(
                    existing.payload_json
                ).model_copy(update={"available_at": existing.available_at})
            evaluation_id = uuid4()
            result = result.model_copy(
                update={"evaluation_id": evaluation_id, "fingerprint": identity}
            )
            for outcome in outcomes:
                await session.execute(
                    text("""
                    INSERT INTO decision_evaluation_sources
                    (evaluation_id, trial_id, snapshot_id, published_at)
                    VALUES (:evaluation_id, :trial_id, :snapshot_id, :published_at)
                """),
                    dict(
                        evaluation_id=evaluation_id,
                        trial_id=outcome.trial_id,
                        snapshot_id=outcome.snapshot_id,
                        published_at=outcome.published_at,
                    ),
                )
            stored = (
                await session.execute(
                    text("""
                INSERT INTO decision_outcome_evaluations
                (id, decision_id, execution_id, evaluation_at, status, fingerprint, payload_json)
                VALUES (:id, :decision_id, :execution_id, :evaluation_at, :status,
                        :fingerprint, :payload_json) RETURNING available_at
            """),
                    dict(
                        id=evaluation_id,
                        decision_id=decision_id,
                        execution_id=execution.id,
                        evaluation_at=evaluation_at,
                        status=status.value,
                        fingerprint=identity,
                        payload_json=result.model_dump_json(),
                    ),
                )
            ).scalar_one()
            if stored < evaluation_at or any(
                source.effective_available_at > stored for source in outcomes
            ):
                raise DecisionOutcomeError("evaluation finalization precedes source availability")
            if status == OutcomeStatus.EVALUATED:
                from app.infrastructure.persistence.decision_refresh import (
                    ensure_account_decision_refresh,
                )

                await ensure_account_decision_refresh(session, decision.social_account_id)
            return result.model_copy(update={"available_at": stored})

    @staticmethod
    def _pending(
        decision_id: UUID, execution_id: UUID | None, evaluation_at: datetime, status: OutcomeStatus
    ) -> DecisionOutcomeEvaluation:
        return DecisionOutcomeEvaluation(
            evaluation_id=None,
            decision_id=decision_id,
            execution_id=execution_id,
            evaluation_at=evaluation_at,
            available_at=None,
            lifecycle_status=status,
            trial_outcomes=(),
            control_median=None,
            treatment_median=None,
            difference=None,
            ratio=None,
            direction=Direction.UNAVAILABLE,
            fingerprint=None,
        )
