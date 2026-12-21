"""Read-only canonical Decision composition and creator disposition workflow."""

import logging
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.decision.decision import DecisionOutputV1, DecisionStatus
from app.decision.outcome import DecisionOutcomeEvaluation, DispositionStatus, ProtocolStatus
from app.decision.presentation import (
    CreatorDecisionViewV1,
    CurrentDecisionResponseV1,
    TrialDisplayV1,
    present,
)
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.decision_outcomes import (
    DecisionOutcomeError,
    DecisionOutcomeService,
)

logger = logging.getLogger(__name__)


class CandidateContentV1(BaseModel):
    content_item_id: UUID
    published_at: datetime
    platform: str
    caption: str | None


class CandidateContentResponseV1(BaseModel):
    items: tuple[CandidateContentV1, ...]
    next_offset: int | None


class CreatorDecisionNotFound(ValueError):
    """The Decision is absent or outside the exact creator/account scope."""


class CreatorDecisionConflict(ValueError):
    """The canonical terminal disposition prevents this action."""


class GetCreatorDecisionView:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession] = SessionLocal,
        outcomes: DecisionOutcomeService | None = None,
    ) -> None:
        self._sessions = sessions
        self._outcomes = outcomes or DecisionOutcomeService(sessions)

    async def database_now(self) -> datetime:
        async with self._sessions() as session:
            value = await session.scalar(text("SELECT clock_timestamp()"))
        assert value is not None
        return value

    async def current(
        self, creator_id: UUID, account_id: UUID, as_of: datetime
    ) -> CurrentDecisionResponseV1:
        async with self._sessions() as session:
            row = (
                (
                    await session.execute(
                        text("""
                    SELECT decision_id FROM decisions
                    WHERE creator_id = :creator AND social_account_id = :account
                      AND available_at <= :as_of
                    ORDER BY available_at DESC, decision_id DESC LIMIT 1
                """),
                        dict(creator=creator_id, account=account_id, as_of=as_of),
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return CurrentDecisionResponseV1(
                state="no_decision", message="No recommendation is ready yet.", decision=None
            )
        # Automatic rows remain historical, but cannot be current for superseded
        # canonical inputs. Manual Stage 14 selection/detail stays unchanged.
        from sqlalchemy import select

        from app.infrastructure.persistence.decision_refresh import (
            DecisionRefresh,
            active_experiment,
        )

        async with self._sessions() as session:
            refresh = await session.scalar(
                select(DecisionRefresh.input_fingerprint).where(
                    DecisionRefresh.decision_id == row.decision_id
                )
            )
            # Only this exact accepted Decision can retain its active plan despite
            # changed recommendation inputs. Another experiment grants no exemption.
            this_active = refresh is not None and await active_experiment(
                session, creator_id, account_id, decision_id=row.decision_id
            )
            if refresh is not None and not this_active:
                # One bounded persisted identity lookup. No semantic selection,
                # context construction, builders, or scheduling belongs in GET.
                current_input = await session.scalar(
                    text("""
                    SELECT CASE WHEN
                      payload->'currentness'->>'identity' = payload->>'validated_identity'
                      AND ((payload->'currentness'->>'next_available_at') IS NULL
                        OR (payload->'currentness'->>'next_available_at')::timestamptz > :as_of)
                      AND NOT EXISTS (
                        SELECT 1 FROM jsonb_array_elements(
                          payload->'currentness'->'sources') source
                        LEFT JOIN LATERAL (
                          SELECT id, source_revision, sha256, acquisition_state
                          FROM content_media_assets
                          WHERE content_item_id = (source->>'content_id')::uuid
                            AND media_kind = 'video'
                          ORDER BY created_at DESC, id DESC LIMIT 1
                        ) asset ON true
                        WHERE (asset.id::text, asset.source_revision::text,
                               asset.sha256, asset.acquisition_state) IS DISTINCT FROM
                              (source->>'asset_id', source->>'revision',
                               source->>'sha256', source->>'state')
                      )
                      THEN payload->>'validated_input' END
                    FROM outbox_events
                    WHERE event_type = 'decision.refresh.requested'
                      AND deduplication_key = 'decision-refresh:'
                        || CAST(CAST(:account AS uuid) AS text)
                """),
                    {"account": account_id, "as_of": as_of},
                )
                if current_input is None or current_input != refresh:
                    return CurrentDecisionResponseV1(
                        state="no_decision",
                        message="No recommendation is ready yet.",
                        decision=None,
                    )

        view = await self.detail(row.decision_id, creator_id, account_id, as_of)
        return CurrentDecisionResponseV1(state="decision", message=None, decision=view)

    async def detail(
        self, decision_id: UUID, creator_id: UUID, account_id: UUID, as_of: datetime
    ) -> CreatorDecisionViewV1:
        # One short, read-only transaction; no provider call or measurement is made.
        async with self._sessions() as session:
            decision = (
                (
                    await session.execute(
                        text("""
                    SELECT d.decision_id, d.social_account_id, d.output_json, d.available_at,
                           b.id AS draft_id
                    FROM decisions d LEFT JOIN content_briefs b
                      ON b.source_decision_id = d.decision_id AND b.creator_id = d.creator_id
                    WHERE d.decision_id = :id AND d.creator_id = :creator
                      AND d.social_account_id = :account AND d.available_at <= :as_of
                """),
                        dict(id=decision_id, creator=creator_id, account=account_id, as_of=as_of),
                    )
                )
                .mappings()
                .one_or_none()
            )
            if decision is None:
                raise CreatorDecisionNotFound("Decision not found")
            disposition = (
                (
                    await session.execute(
                        text("""
                    SELECT status FROM decision_dispositions
                    WHERE decision_id = :id AND creator_id = :creator
                      AND social_account_id = :account AND available_at <= :as_of
                """),
                        dict(id=decision_id, creator=creator_id, account=account_id, as_of=as_of),
                    )
                )
                .mappings()
                .one_or_none()
            )
            execution = (
                (
                    await session.execute(
                        text("""
                    SELECT id, protocol_status, trial_count FROM decision_executions
                    WHERE decision_id = :id AND creator_id = :creator
                      AND social_account_id = :account AND available_at <= :as_of
                """),
                        dict(id=decision_id, creator=creator_id, account=account_id, as_of=as_of),
                    )
                )
                .mappings()
                .one_or_none()
            )
            trials: tuple[TrialDisplayV1, ...] = ()
            evaluation = None
            deviation_status = None
            deviation_available_at = None
            if execution is not None:
                deviation = (
                    (
                        await session.execute(
                            text("""
                        SELECT status, available_at FROM decision_execution_deviations
                        WHERE execution_id = :id AND available_at <= :as_of
                    """),
                            dict(id=execution.id, as_of=as_of),
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                deviation_status = deviation.status if deviation else None
                deviation_available_at = deviation.available_at if deviation else None
                trial_rows = (
                    (
                        await session.execute(
                            text("""
                        SELECT t.trial_number, t.condition, t.presence,
                               p.content_item_id, c.published_at, c.platform,
                               left(c.caption, 280) AS caption
                        FROM decision_execution_trials t
                        LEFT JOIN decision_trial_publications p
                          ON p.trial_id = t.id AND p.available_at <= :as_of
                        LEFT JOIN content_items c ON c.id = p.content_item_id
                        WHERE t.execution_id = :id ORDER BY t.trial_number
                    """),
                            dict(id=execution.id, as_of=as_of),
                        )
                    )
                    .mappings()
                    .all()
                )
                trials = tuple(TrialDisplayV1(**row) for row in trial_rows)
                latest = (
                    (
                        await session.execute(
                            text("""
                        SELECT id, payload_json, available_at
                        FROM decision_outcome_evaluations
                        WHERE decision_id = :decision AND execution_id = :execution
                          AND available_at <= :as_of AND evaluation_at <= :as_of
                        ORDER BY available_at DESC, id DESC LIMIT 1
                    """),
                            dict(decision=decision_id, execution=execution.id, as_of=as_of),
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if latest is not None:
                    evaluation = DecisionOutcomeEvaluation.model_validate_json(
                        latest.payload_json
                    ).model_copy(update={"available_at": latest.available_at})
        output = DecisionOutputV1.model_validate_json(decision.output_json)
        if execution is not None:
            experiment = output.experiment_proposal
            if (
                experiment is None
                or execution.trial_count != experiment.trial_count
                or len(trials) != execution.trial_count
                or tuple(trial.trial_number for trial in trials)
                != tuple(range(1, execution.trial_count + 1))
                or any(
                    trial.content_item_id is not None and trial.published_at is None
                    for trial in trials
                )
            ):
                raise ValueError("stored execution plan is incomplete or differs from Decision")
        return present(
            decision_id=decision_id,
            social_account_id=decision.social_account_id,
            available_at=decision.available_at,
            output=output,
            disposition=disposition.status if disposition else None,
            execution_id=execution.id if execution else None,
            protocol_status=execution.protocol_status if execution else None,
            deviation_status=deviation_status,
            deviation_available_at=deviation_available_at,
            as_of=as_of,
            trials=trials,
            evaluation=evaluation,
        ).model_copy(update={"draft_id": decision.draft_id})

    async def dispose(
        self,
        decision_id: UUID,
        creator_id: UUID,
        account_id: UUID,
        status: DispositionStatus,
        as_of: datetime,
    ) -> CreatorDecisionViewV1:
        view = await self.detail(decision_id, creator_id, account_id, as_of)
        if view.canonical_status not in (
            DecisionStatus.WEAK_EVIDENCE_EXPERIMENT,
            DecisionStatus.PERSONALIZED_EXPERIMENT,
        ):
            raise CreatorDecisionConflict("Only experiment Decisions can be disposed")
        try:
            await self._outcomes.record_disposition(decision_id, creator_id, account_id, status)
            if status == DispositionStatus.ACCEPTED:
                # Stage 13 owns the idempotent plan. A retry repairs the gap between
                # these two committed operations without creating another plan.
                await self._outcomes.create_execution(decision_id, creator_id, account_id)
        except DecisionOutcomeError as error:
            raise CreatorDecisionConflict(str(error)) from error
        # The action can commit after the supplied read cutoff. Use the same
        # database clock that stamps Stage 13 availability for the response.
        return await self.detail(decision_id, creator_id, account_id, await self.database_now())

    async def _linkable_view(
        self,
        decision_id: UUID,
        trial_number: int,
        creator_id: UUID,
        account_id: UUID,
        as_of: datetime,
    ) -> CreatorDecisionViewV1:
        view = await self.detail(decision_id, creator_id, account_id, as_of)
        if (
            view.disposition != "accepted"
            or view.execution_id is None
            or view.execution_protocol is None
            or view.execution_protocol.status != "on_protocol"
        ):
            raise CreatorDecisionConflict("An accepted experiment on protocol is required")
        if not any(trial.trial_number == trial_number for trial in view.trials):
            raise CreatorDecisionConflict("Trial is outside the execution plan")
        return view

    async def candidates(
        self,
        decision_id: UUID,
        trial_number: int,
        creator_id: UUID,
        account_id: UUID,
        as_of: datetime,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> CandidateContentResponseV1:
        if not 1 <= limit <= 50 or not 0 <= offset <= 10000:
            raise CreatorDecisionConflict("Invalid candidate page")
        view = await self._linkable_view(decision_id, trial_number, creator_id, account_id, as_of)
        if any(t.trial_number == trial_number and t.content_item_id for t in view.trials):
            raise CreatorDecisionConflict("Trial already linked")
        async with self._sessions() as session:
            rows = (
                (
                    await session.execute(
                        text("""
                SELECT c.id AS content_item_id, c.published_at, c.platform,
                       left(c.caption, 280) AS caption
                FROM content_items c
                JOIN social_accounts a ON a.id = c.social_account_id
                JOIN decision_executions e ON e.id = :execution
                WHERE a.creator_id = :creator AND c.social_account_id = :account
                  AND c.platform = a.platform AND c.kind = 'short_video'
                  AND c.published_at >= e.available_at AND c.published_at <= :as_of
                  AND c.fetched_at <= :as_of AND c.created_at <= :as_of
                  AND NOT EXISTS (
                    SELECT 1 FROM decision_trial_publications p WHERE p.content_item_id = c.id
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM content_briefs b WHERE b.published_content_item_id = c.id
                      AND b.source_decision_id IS NOT NULL
                  )
                ORDER BY c.published_at DESC, c.id DESC LIMIT :limit OFFSET :offset
            """),
                        dict(
                            execution=view.execution_id,
                            creator=creator_id,
                            account=account_id,
                            as_of=as_of,
                            limit=limit + 1,
                            offset=offset,
                        ),
                    )
                )
                .mappings()
                .all()
            )
        return CandidateContentResponseV1(
            items=tuple(CandidateContentV1(**row) for row in rows[:limit]),
            next_offset=offset + limit if len(rows) > limit and offset + limit <= 10000 else None,
        )

    async def link_content(
        self,
        decision_id: UUID,
        trial_number: int,
        content_item_id: UUID,
        creator_id: UUID,
        account_id: UUID,
        as_of: datetime,
    ) -> CreatorDecisionViewV1:
        view = await self._linkable_view(decision_id, trial_number, creator_id, account_id, as_of)
        assert view.execution_id is not None
        async with self._sessions() as session:
            visible = await session.scalar(
                text("""
                SELECT c.id FROM content_items c
                JOIN social_accounts a ON a.id = c.social_account_id
                WHERE c.id = :id AND c.social_account_id = :account AND a.creator_id = :creator
                  AND c.fetched_at <= :as_of AND c.created_at <= :as_of
            """),
                dict(id=content_item_id, account=account_id, creator=creator_id, as_of=as_of),
            )
        if visible is None:
            raise CreatorDecisionConflict("Published content is not eligible")
        try:
            await self._outcomes.link_published_trial(
                view.execution_id, trial_number, content_item_id, creator_id, account_id
            )
        except DecisionOutcomeError as error:
            logger.info(
                "creator_trial_link_rejected decision_id=%s trial_number=%s",
                str(decision_id),
                trial_number,
                extra={"decision_id": str(decision_id), "trial_number": trial_number},
            )
            raise CreatorDecisionConflict(
                "Published content cannot be linked to this trial"
            ) from error
        logger.info(
            "creator_trial_linked decision_id=%s trial_number=%s content_item_id=%s",
            str(decision_id),
            trial_number,
            str(content_item_id),
            extra={
                "decision_id": str(decision_id),
                "trial_number": trial_number,
                "content_item_id": str(content_item_id),
            },
        )
        return await self.detail(decision_id, creator_id, account_id, await self.database_now())

    async def abandon(
        self,
        decision_id: UUID,
        creator_id: UUID,
        account_id: UUID,
        as_of: datetime,
    ) -> CreatorDecisionViewV1:
        view = await self.detail(decision_id, creator_id, account_id, as_of)
        if view.execution_id is None or view.execution_protocol is None:
            raise CreatorDecisionConflict("An execution plan is required")
        if view.execution_protocol.status == "abandoned":
            return view
        if view.execution_protocol.status != "on_protocol":
            raise CreatorDecisionConflict("Execution already has a deviation")
        try:
            await self._outcomes.record_deviation(
                view.execution_id,
                creator_id,
                ProtocolStatus.ABANDONED,
                "Creator abandoned experiment",
            )
        except DecisionOutcomeError as error:
            raise CreatorDecisionConflict("Experiment cannot be abandoned") from error
        return await self.detail(decision_id, creator_id, account_id, await self.database_now())
