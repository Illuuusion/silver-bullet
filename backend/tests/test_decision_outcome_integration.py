"""Real PostgreSQL contracts for explicit Decision experiment lineage."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial as bind_session
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.creator_auth import get_creator_id
from app.api.routes.decisions import get_view_service
from app.content.models import ContentItem, ContentKind, MetricSnapshot
from app.creators.models import Creator
from app.decision.context import RoutingStatus
from app.decision.decision import DecisionStatus
from app.decision.generate import output_bytes
from app.decision.outcome import (
    PLAN_POLICY,
    DecisionOutcomeEvaluation,
    Direction,
    DispositionStatus,
    OutcomeStatus,
    ProtocolStatus,
    fingerprint,
    plan_conditions,
)
from app.decision.wire import model_context_json
from app.infrastructure.database import get_session
from app.infrastructure.persistence.creator_decision_views import GetCreatorDecisionView
from app.infrastructure.persistence.decision_outcomes import (
    DecisionOutcomeError,
    DecisionOutcomeService,
)
from app.infrastructure.persistence.decisions import DecisionRow
from app.main import app
from app.social.models import ProviderPayload, ProviderResourceType, SocialAccount, SocialPlatform
from test_decision_v1 import context, output
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import (
    isolated_migration_db as isolated_migration_db,
)


async def _api_session(db: MigrationDatabase) -> AsyncIterator[AsyncSession]:
    async with db.sessions() as session:
        yield session


async def _seed(
    db: MigrationDatabase,
    status: DecisionStatus = DecisionStatus.WEAK_EVIDENCE_EXPERIMENT,
    *,
    available_at: datetime | None = None,
):
    creator_id, account_id, decision_id = uuid4(), uuid4(), uuid4()
    older = available_at or datetime.now(UTC) - timedelta(days=6)
    routing = {
        DecisionStatus.GENERIC_IDEATION: RoutingStatus.GENERIC_ONLY,
        DecisionStatus.ABSTAIN: RoutingStatus.ABSTAIN,
        DecisionStatus.WEAK_EVIDENCE_EXPERIMENT: RoutingStatus.WEAK_EVIDENCE_EXPERIMENT,
        DecisionStatus.PERSONALIZED_EXPERIMENT: RoutingStatus.PERSONALIZED_EXPERIMENT_READY,
    }[status]
    ctx = context(routing, creator_id=creator_id, account_id=account_id)
    result = output(ctx, status)
    async with db.sessions.begin() as session:
        session.add(Creator(id=creator_id, display_name="outcome"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=older,
            )
        )
        await session.flush()
        session.add(
            DecisionRow(
                decision_id=decision_id,
                creator_id=creator_id,
                social_account_id=account_id,
                context_fingerprint=ctx.context_fingerprint,
                decision_schema_version=1,
                status=status.value,
                context_json=ctx.canonical_json().decode(),
                model_context_json=model_context_json(ctx),
                output_json=output_bytes(result).decode(),
                producer_json="{}",
                generated_at=older,
                attempt_count=1,
                available_at=older,
            )
        )
    return creator_id, account_id, decision_id, older


async def _direct_plan(
    db: MigrationDatabase,
    creator_id: UUID,
    account_id: UUID,
    decision_id: UUID,
    *,
    variable: str = "hook_presence",
    metric: str = "views",
    horizon: str = "24h",
    trial_count: int = 4,
    policy: str = PLAN_POLICY,
    wrong_fingerprint: bool = False,
    wrong_trial: bool = False,
    extra_trial: bool = False,
    missing_trial_number: bool = False,
    disposition_status: DispositionStatus = DispositionStatus.ACCEPTED,
) -> tuple[UUID, list[UUID]]:
    """Bypass application validation to exercise the evaluator's trust boundary."""
    disposition = await DecisionOutcomeService(db.sessions).record_disposition(
        decision_id, creator_id, account_id, disposition_status
    )
    execution_id = uuid4()
    trial_ids = [uuid4() for _ in range(4 + int(extra_trial))]
    plan_fingerprint = fingerprint(
        [
            str(decision_id),
            "hook_presence",
            "absent",
            "present",
            "views",
            "24h",
            PLAN_POLICY,
            [condition.value for condition in plan_conditions(4)],
        ]
    )
    async with db.sessions.begin() as session:
        await session.execute(
            text("""
            INSERT INTO decision_executions
            (id, decision_id, disposition_id, creator_id, social_account_id,
             variable, control_condition, treatment_condition, metric, horizon,
             trial_count, plan_policy, fingerprint, protocol_status)
            VALUES (:id, :decision_id, :disposition_id, :creator_id, :account_id,
                    :variable, 'absent', 'present', :metric, :horizon,
                    :trial_count, :policy, :fingerprint, 'on_protocol')
        """),
            dict(
                id=execution_id,
                decision_id=decision_id,
                disposition_id=disposition.disposition_id,
                creator_id=creator_id,
                account_id=account_id,
                variable=variable,
                metric=metric,
                horizon=horizon,
                trial_count=trial_count,
                policy=policy,
                fingerprint=uuid4().hex * 2 if wrong_fingerprint else plan_fingerprint,
            ),
        )
        for number, trial_id in enumerate(trial_ids, 1):
            control = number % 2 == 1 or (wrong_trial and number == 2)
            stored_number = number + 1 if missing_trial_number and number >= 3 else number
            await session.execute(
                text("""
                INSERT INTO decision_execution_trials
                (id, execution_id, trial_number, condition, presence)
                VALUES (:id, :execution_id, :number, :condition, :presence)
            """),
                dict(
                    id=trial_id,
                    execution_id=execution_id,
                    number=stored_number,
                    condition="control" if control else "treatment",
                    presence="absent" if control else "present",
                ),
            )
    return execution_id, trial_ids


@pytest.mark.integration
@pytest.mark.asyncio
async def test_disposition_plan_and_rejections(isolated_migration_db: MigrationDatabase) -> None:
    db = isolated_migration_db
    service = DecisionOutcomeService(db.sessions)
    creator, account, decision, _ = await _seed(db)
    accepted = await service.record_disposition(
        decision, creator, account, DispositionStatus.ACCEPTED
    )
    assert accepted.status == DispositionStatus.ACCEPTED
    assert (
        await service.record_disposition(decision, creator, account, DispositionStatus.ACCEPTED)
        == accepted
    )
    plan = await service.create_execution(decision, creator, account)
    assert (
        await service.create_execution(decision, creator, account)
    ).fingerprint == plan.fingerprint
    assert [trial.condition.value for trial in plan.trials] == [
        "control",
        "treatment",
        "control",
        "treatment",
    ]
    assert [trial.presence.value for trial in plan.trials] == [
        "absent",
        "present",
        "absent",
        "present",
    ]
    async with db.sessions() as session:
        published_at = await session.scalar(text("SELECT clock_timestamp()"))
    assert published_at is not None
    content_ids: list[UUID] = []
    async with db.sessions.begin() as session:
        for number in range(4):
            item = ContentItem(
                social_account_id=account,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=f"new-trial-{number}",
                kind=ContentKind.SHORT_VIDEO,
                published_at=published_at,
                raw_payload={},
                fetched_at=published_at,
            )
            session.add(item)
            await session.flush()
            content_ids.append(item.id)
    for number, item_id in enumerate(content_ids, 1):
        await service.link_published_trial(plan.execution_id, number, item_id, creator, account)
    async with db.sessions() as session:
        evaluation_at = await session.scalar(text("SELECT clock_timestamp()"))
    assert evaluation_at is not None
    immature = await service.evaluate(decision, evaluation_at)
    assert immature.lifecycle_status == OutcomeStatus.PENDING_MATURITY
    assert immature.trial_outcomes == ()
    with pytest.raises(DecisionOutcomeError, match="scope"):
        await service.record_disposition(decision, uuid4(), account, DispositionStatus.ACCEPTED)
    with pytest.raises(DecisionOutcomeError, match="terminal"):
        await service.record_disposition(decision, creator, account, DispositionStatus.REJECTED)
    other_creator, other_account, rejected, _ = await _seed(db)
    async with db.sessions.begin() as session:
        foreign_item = ContentItem(
            social_account_id=other_account,
            platform=SocialPlatform.INSTAGRAM,
            external_content_id="foreign",
            kind=ContentKind.SHORT_VIDEO,
            published_at=published_at,
            raw_payload={},
            fetched_at=published_at,
        )
        session.add(foreign_item)
        await session.flush()
        foreign_id = foreign_item.id
    with pytest.raises(DecisionOutcomeError, match="scope"):
        await service.link_published_trial(plan.execution_id, 1, foreign_id, creator, account)
    await service.record_deviation(
        plan.execution_id, creator, ProtocolStatus.DEVIATED, "Changed the intervention"
    )
    async with db.sessions() as session:
        deviated_at = await session.scalar(text("SELECT clock_timestamp()"))
    assert deviated_at is not None
    deviated = await service.evaluate(decision, deviated_at)
    assert deviated.lifecycle_status == OutcomeStatus.NOT_EVALUABLE
    assert deviated.difference is None
    await service.record_disposition(
        rejected, other_creator, other_account, DispositionStatus.REJECTED
    )
    with pytest.raises(DecisionOutcomeError, match="accepted"):
        await service.create_execution(rejected, other_creator, other_account)
    generic_creator, generic_account, generic, _ = await _seed(db, DecisionStatus.GENERIC_IDEATION)
    await service.record_disposition(
        generic, generic_creator, generic_account, DispositionStatus.ACCEPTED
    )
    with pytest.raises(DecisionOutcomeError, match="experiment"):
        await service.create_execution(generic, generic_creator, generic_account)
    abstain_creator, abstain_account, abstain, _ = await _seed(db, DecisionStatus.ABSTAIN)
    await service.record_disposition(
        abstain, abstain_creator, abstain_account, DispositionStatus.ACCEPTED
    )
    with pytest.raises(DecisionOutcomeError, match="experiment"):
        await service.create_execution(abstain, abstain_creator, abstain_account)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("later_protocol", [ProtocolStatus.ABANDONED, ProtocolStatus.DEVIATED])
async def test_exact_publication_metric_and_immutable_evaluation(
    isolated_migration_db: MigrationDatabase,
    later_protocol: ProtocolStatus,
) -> None:
    db = isolated_migration_db
    service = DecisionOutcomeService(db.sessions)
    creator, account, decision, older = await _seed(db)
    # Seed historically available intent so a real 24-hour horizon can be tested now.
    execution_id, disposition_id = uuid4(), uuid4()
    published = older + timedelta(hours=1)
    trial_ids = [uuid4() for _ in range(4)]
    plan_fingerprint = fingerprint(
        [
            str(decision),
            "hook_presence",
            "absent",
            "present",
            "views",
            "24h",
            PLAN_POLICY,
            [condition.value for condition in plan_conditions(4)],
        ]
    )
    async with db.sessions.begin() as session:
        await session.execute(
            text("""
            INSERT INTO decision_dispositions
            (id, decision_id, creator_id, social_account_id, status, decision_status, available_at)
            VALUES (:id, :decision, :creator, :account, 'accepted',
                    'weak_evidence_experiment', :available)
        """),
            dict(
                id=disposition_id,
                decision=decision,
                creator=creator,
                account=account,
                available=older + timedelta(minutes=1),
            ),
        )
        await session.execute(
            text("""
            INSERT INTO decision_executions
            (id, decision_id, disposition_id, creator_id, social_account_id, variable,
             control_condition, treatment_condition, metric, horizon, trial_count,
             plan_policy, fingerprint, protocol_status, available_at)
            VALUES (:id, :decision, :disposition, :creator, :account, 'hook_presence',
                    'absent', 'present', 'views', '24h', 4,
                    'alternating-control-first-v1', :fingerprint, 'on_protocol', :available)
        """),
            dict(
                id=execution_id,
                decision=decision,
                disposition=disposition_id,
                creator=creator,
                account=account,
                fingerprint=plan_fingerprint,
                available=older + timedelta(minutes=2),
            ),
        )
        for number, trial_id in enumerate(trial_ids, 1):
            control = number % 2 == 1
            await session.execute(
                text("""
                INSERT INTO decision_execution_trials
                (id, execution_id, trial_number, condition, presence)
                VALUES (:id, :execution, :number, :condition, :presence)
            """),
                dict(
                    id=trial_id,
                    execution=execution_id,
                    number=number,
                    condition="control" if control else "treatment",
                    presence="absent" if control else "present",
                ),
            )
    async with db.sessions() as session:
        pending_at = await session.scalar(text("SELECT clock_timestamp()"))
    assert pending_at is not None
    pending = await service.evaluate(decision, pending_at)
    assert pending.lifecycle_status == OutcomeStatus.PENDING_PUBLICATION
    values = [Decimal(0), Decimal(20), Decimal(10), Decimal(30)]
    content_ids: list[UUID] = []
    payload_ids: list[UUID] = []
    async with db.sessions.begin() as session:
        for number in range(1, 5):
            item = ContentItem(
                social_account_id=account,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=f"trial-{number}",
                kind=ContentKind.SHORT_VIDEO,
                published_at=published,
                raw_payload={},
                fetched_at=published,
            )
            session.add(item)
            await session.flush()
            content_ids.append(item.id)
            payload = ProviderPayload(
                platform=SocialPlatform.INSTAGRAM,
                resource_type=ProviderResourceType.METRICS,
                external_id=f"trial-metric-{number}",
                social_account_id=account,
                content_item_id=item.id,
                payload_sha256=f"{number:064x}",
                payload={},
                fetched_at=published + timedelta(hours=25),
            )
            session.add(payload)
            await session.flush()
            payload_ids.append(payload.id)
    for number, item_id in enumerate(content_ids, 1):
        await service.link_published_trial(execution_id, number, item_id, creator, account)
    # Every trial is linked and mature, but Stage 13 has not evaluated them.
    presentation = GetCreatorDecisionView(db.sessions)
    pending_evaluation_view = await presentation.detail(
        decision, creator, account, await presentation.database_now()
    )
    assert pending_evaluation_view.outcome is not None
    assert pending_evaluation_view.outcome.lifecycle_status == "evaluation_pending"
    assert pending_evaluation_view.outcome.canonical_evaluation_status is None
    with pytest.raises(DecisionOutcomeError, match="linked"):
        await service.link_published_trial(execution_id, 1, content_ids[1], creator, account)
    async with db.sessions() as session:
        missing_at = await session.scalar(text("SELECT clock_timestamp()"))
    assert missing_at is not None
    missing = await service.evaluate(decision, missing_at)
    assert missing.lifecycle_status == OutcomeStatus.MISSING_OBSERVATION
    assert missing.trial_outcomes == ()
    assert missing.control_median is None
    async with db.sessions.begin() as session:
        session.add(
            MetricSnapshot(
                content_item_id=content_ids[0],
                provider_payload_id=payload_ids[0],
                metric_name="views",
                metric_value=values[0],
                observed_at=published + timedelta(hours=24),
                fetched_at=published + timedelta(hours=25),
                metric_available_at=published + timedelta(hours=25),
            )
        )
    async with db.sessions() as session:
        partial_at = await session.scalar(text("SELECT clock_timestamp()"))
    assert partial_at is not None
    partial = await service.evaluate(decision, partial_at)
    assert partial.lifecycle_status == OutcomeStatus.PARTIALLY_EVALUATED
    assert partial.trial_outcomes[0].observed_value == Decimal(0)
    assert partial.difference is None
    async with db.sessions.begin() as session:
        session.add(
            MetricSnapshot(
                content_item_id=content_ids[1],
                provider_payload_id=payload_ids[1],
                metric_name="views",
                metric_value=Decimal(999),
                observed_at=published + timedelta(hours=24),
                fetched_at=published + timedelta(hours=25),
                metric_available_at=partial_at + timedelta(days=1),
            )
        )
        await session.execute(
            text("""
            INSERT INTO metric_snapshots
            (id, content_item_id, provider_payload_id, metric_name, metric_value,
             observed_at, fetched_at, metric_available_at)
            VALUES (:id, :content, :payload, 'views', 999,
                    :observed, :fetched, NULL)
        """),
            dict(
                id=uuid4(),
                content=content_ids[2],
                payload=payload_ids[2],
                observed=published + timedelta(hours=24),
                fetched=published + timedelta(hours=25),
            ),
        )
    async with db.sessions() as session:
        future_exclusion_at = await session.scalar(text("SELECT clock_timestamp()"))
    assert future_exclusion_at is not None
    future_exclusion = await service.evaluate(decision, future_exclusion_at)
    assert len(future_exclusion.trial_outcomes) == 1
    async with db.sessions.begin() as session:
        for index in range(1, 4):
            session.add(
                MetricSnapshot(
                    content_item_id=content_ids[index],
                    provider_payload_id=payload_ids[index],
                    metric_name="views",
                    metric_value=values[index],
                    observed_at=published
                    + timedelta(hours=24, minutes=1 if index in (1, 2) else 0),
                    fetched_at=published + timedelta(hours=25),
                    metric_available_at=published + timedelta(hours=25),
                )
            )
    async with db.sessions() as session:
        evaluation_at = await session.scalar(text("SELECT clock_timestamp()"))
    assert evaluation_at is not None
    result = await service.evaluate(decision, evaluation_at)
    assert result.lifecycle_status == OutcomeStatus.EVALUATED
    assert result.control_median == Decimal(5)
    assert result.treatment_median == Decimal(25)
    assert result.difference == Decimal(20)
    assert result.ratio == Decimal(5)
    assert result.direction == Direction.TREATMENT_HIGHER
    assert result.descriptive_only
    assert len(result.trial_outcomes) == 4
    assert all(outcome.snapshot_id for outcome in result.trial_outcomes)
    assert result.trial_outcomes[1].observed_value == Decimal(20)
    assert all(outcome.published_at == published for outcome in result.trial_outcomes)
    assert result.trial_outcomes[1].observed_at == published + timedelta(hours=24, minutes=1)
    assert result.trial_outcomes[2].observed_value == Decimal(10)
    assert result.available_at is not None and result.available_at >= result.evaluation_at
    assert result.evaluation_id is not None
    # Stage 14 reads the finalized Stage 13 artifact without measuring again.
    assert partial.available_at is not None
    partial_view = await presentation.detail(decision, creator, account, partial.available_at)
    assert partial_view.outcome is not None
    assert partial_view.outcome.lifecycle_status == OutcomeStatus.PARTIALLY_EVALUATED
    complete_view = await presentation.detail(decision, creator, account, result.available_at)
    assert complete_view.outcome is not None
    assert complete_view.outcome.lifecycle_status == OutcomeStatus.EVALUATED
    assert complete_view.outcome.control_median == Decimal(5)
    assert complete_view.outcome.ratio == Decimal(5)
    assert complete_view.outcome.descriptive_only
    app.dependency_overrides[get_creator_id] = lambda: creator
    app.dependency_overrides[get_view_service] = lambda: presentation
    app.dependency_overrides[get_session] = bind_session(_api_session, db)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                f"/api/v1/decisions/{decision}",
                headers={"X-Development-Social-Account-Id": str(account)},
            )
        assert response.status_code == 200
        for field, expected in (
            ("control_median", Decimal(5)),
            ("treatment_median", Decimal(25)),
            ("difference", Decimal(20)),
            ("ratio", Decimal(5)),
        ):
            wire = response.json()["outcome"][field]
            assert isinstance(wire, str)
            assert Decimal(wire) == expected
        assert response.json()["outcome"]["descriptive_only"] is True
        assert "observed" in response.json()["outcome"]["message"].lower()
    finally:
        app.dependency_overrides.clear()
    repeated = await service.evaluate(decision, evaluation_at)
    assert repeated.evaluation_id == result.evaluation_id
    assert repeated.fingerprint == result.fingerprint
    concurrent = await asyncio.gather(
        service.evaluate(decision, evaluation_at),
        service.evaluate(decision, evaluation_at),
    )
    assert {row.evaluation_id for row in concurrent} == {result.evaluation_id}
    async with db.sessions() as session:
        later_at = await session.scalar(text("SELECT clock_timestamp()"))
    assert later_at is not None
    later = await service.evaluate(decision, later_at)
    assert later.evaluation_id != result.evaluation_id
    assert later.trial_outcomes == result.trial_outcomes
    with pytest.raises(DBAPIError, match="immutable"):
        async with db.sessions.begin() as session:
            await session.execute(
                text("DELETE FROM decision_outcome_evaluations WHERE id = :id"),
                {"id": result.evaluation_id},
            )
    with pytest.raises(DBAPIError, match="immutable"):
        async with db.sessions.begin() as session:
            await session.execute(
                text(
                    "UPDATE decision_outcome_evaluations SET status = 'not_evaluable' "
                    "WHERE id = :id"
                ),
                {"id": result.evaluation_id},
            )
    with pytest.raises(DBAPIError, match="immutable"):
        async with db.sessions.begin() as session:
            await session.execute(
                text(
                    "DELETE FROM decision_evaluation_sources "
                    "WHERE evaluation_id = :evaluation AND trial_id = :trial"
                ),
                {"evaluation": result.evaluation_id, "trial": result.trial_outcomes[0].trial_id},
            )
    with pytest.raises(DBAPIError, match="immutable"):
        async with db.sessions.begin() as session:
            await session.execute(
                text("""
                UPDATE decision_evaluation_sources SET published_at = :changed
                WHERE evaluation_id = :evaluation AND trial_id = :trial
            """),
                dict(
                    changed=published + timedelta(hours=1),
                    evaluation=result.evaluation_id,
                    trial=result.trial_outcomes[0].trial_id,
                ),
            )
    with pytest.raises(DBAPIError, match="immutable"):
        async with db.sessions.begin() as session:
            await session.execute(
                text("UPDATE metric_snapshots SET metric_value = 999 WHERE id = :id"),
                {"id": result.trial_outcomes[0].snapshot_id},
            )
    with pytest.raises(DBAPIError, match="sources differ from payload"):
        async with db.sessions.begin() as session:
            mismatch_id = uuid4()
            await session.execute(
                text("""
                INSERT INTO decision_evaluation_sources
                (evaluation_id, trial_id, snapshot_id, published_at)
                VALUES (:evaluation, :trial, :snapshot, :published_at)
            """),
                dict(
                    evaluation=mismatch_id,
                    trial=result.trial_outcomes[0].trial_id,
                    snapshot=result.trial_outcomes[0].snapshot_id,
                    published_at=published,
                ),
            )
            await session.execute(
                text("""
                INSERT INTO decision_outcome_evaluations
                (id, decision_id, execution_id, evaluation_at, status, fingerprint,
                 payload_json)
                VALUES (:id, :decision, :execution, :cutoff, 'evaluated',
                        :fingerprint, :payload)
            """),
                dict(
                    id=mismatch_id,
                    decision=decision,
                    execution=execution_id,
                    cutoff=evaluation_at,
                    fingerprint=uuid4().hex * 2,
                    payload=result.model_dump_json(),
                ),
            )
    async with db.sessions.begin() as session:
        await session.execute(text("SELECT 1"))
        boundary = await session.scalar(text("SELECT clock_timestamp()"))
        assert boundary is not None
        await asyncio.sleep(0.02)
        race_id = uuid4()
        race_fingerprint = uuid4().hex * 2
        for outcome in result.trial_outcomes:
            await session.execute(
                text("""
                INSERT INTO decision_evaluation_sources
                (evaluation_id, trial_id, snapshot_id, published_at)
                VALUES (:evaluation, :trial, :snapshot, :published_at)
            """),
                dict(
                    evaluation=race_id,
                    trial=outcome.trial_id,
                    snapshot=outcome.snapshot_id,
                    published_at=outcome.published_at,
                ),
            )
        clocks = (
            await session.execute(
                text("""
            INSERT INTO decision_outcome_evaluations
            (id, decision_id, execution_id, evaluation_at, status, fingerprint, payload_json)
            VALUES (:id, :decision, :execution, :cutoff, 'evaluated', :fingerprint, :payload)
            RETURNING created_at, available_at
        """),
                dict(
                    id=race_id,
                    decision=decision,
                    execution=execution_id,
                    cutoff=evaluation_at,
                    fingerprint=race_fingerprint,
                    payload=result.model_copy(
                        update={"evaluation_id": race_id, "fingerprint": race_fingerprint}
                    ).model_dump_json(),
                ),
            )
        ).one()
        assert clocks.created_at <= boundary < clocks.available_at
    other_creator, other_account, other_decision, _ = await _seed(db)
    _, other_trials = await _direct_plan(db, other_creator, other_account, other_decision)
    async with db.sessions() as session:
        before = (
            await session.execute(
                text("""
            SELECT payload_json, fingerprint, available_at FROM decision_outcome_evaluations
            WHERE id = :id
        """),
                {"id": result.evaluation_id},
            )
        ).one()
        source_count = await session.scalar(
            text("SELECT count(*) FROM decision_evaluation_sources WHERE evaluation_id = :id"),
            {"id": result.evaluation_id},
        )
    assert source_count == 4
    with pytest.raises(DBAPIError, match="sources are sealed"):
        async with db.sessions.begin() as session:
            await session.execute(
                text("""
                INSERT INTO decision_evaluation_sources
                (evaluation_id, trial_id, snapshot_id, published_at)
                VALUES (:evaluation, :trial, :snapshot, :published_at)
            """),
                dict(
                    evaluation=result.evaluation_id,
                    trial=other_trials[0],
                    snapshot=result.trial_outcomes[0].snapshot_id,
                    published_at=published,
                ),
            )
    async with db.sessions() as session:
        after = (
            await session.execute(
                text("""
            SELECT payload_json, fingerprint, available_at FROM decision_outcome_evaluations
            WHERE id = :id
        """),
                {"id": result.evaluation_id},
            )
        ).one()
        after_count = await session.scalar(
            text("SELECT count(*) FROM decision_evaluation_sources WHERE evaluation_id = :id"),
            {"id": result.evaluation_id},
        )
    assert after == before and after_count == source_count
    async with db.sessions.begin() as session:
        await session.execute(
            text("""
            UPDATE content_items SET published_at = :changed WHERE id = :id
        """),
            {"changed": published + timedelta(seconds=30), "id": content_ids[1]},
        )
    reloaded = DecisionOutcomeEvaluation.model_validate_json(after.payload_json)
    assert reloaded.trial_outcomes[1].published_at == published
    assert reloaded.trial_outcomes[1].observed_at == (
        reloaded.trial_outcomes[1].published_at + timedelta(hours=24, minutes=1)
    )
    assert reloaded.trial_outcomes[1].snapshot_id == result.trial_outcomes[1].snapshot_id
    assert after.fingerprint == result.fingerprint
    revised = await service.evaluate(decision, await _cutoff(db))
    assert revised.lifecycle_status == OutcomeStatus.EVALUATED
    assert tuple(outcome.snapshot_id for outcome in revised.trial_outcomes) == tuple(
        outcome.snapshot_id for outcome in result.trial_outcomes
    )
    assert revised.fingerprint != result.fingerprint
    # A later canonical protocol event is independent of the immutable comparison.
    before_event = await _cutoff(db)
    prior_view = await presentation.detail(decision, creator, account, before_event)
    assert prior_view.outcome is not None
    assert prior_view.outcome.lifecycle_status == OutcomeStatus.EVALUATED
    assert prior_view.execution_protocol is not None
    assert prior_view.execution_protocol.status == ProtocolStatus.ON_PROTOCOL
    await service.record_deviation(execution_id, creator, later_protocol, "Creator stopped plan")
    async with db.sessions() as session:
        event_available_at = await session.scalar(
            text("SELECT available_at FROM decision_execution_deviations WHERE execution_id = :id"),
            {"id": execution_id},
        )
    assert event_available_at is not None and event_available_at > before_event
    historical_view = await presentation.detail(decision, creator, account, before_event)
    assert historical_view == prior_view
    after_event = await presentation.detail(decision, creator, account, event_available_at)
    assert after_event.outcome == prior_view.outcome
    assert after_event.execution_protocol is not None
    assert after_event.execution_protocol.status == later_protocol
    assert after_event.execution_protocol.deviation_available_at == event_available_at
    app.dependency_overrides[get_creator_id] = lambda: creator
    app.dependency_overrides[get_view_service] = lambda: presentation
    app.dependency_overrides[get_session] = bind_session(_api_session, db)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                f"/api/v1/decisions/{decision}",
                headers={
                    "X-Development-Social-Account-Id": str(account),
                },
            )
        assert response.status_code == 200
        wire = response.json()
        assert wire["execution_protocol"]["status"] == later_protocol.value
        assert wire["outcome"]["lifecycle_status"] == "evaluated"
        assert wire["outcome"]["evaluation_id"] == str(prior_view.outcome.evaluation_id)
        assert wire["outcome"]["descriptive_only"] is True
        assert wire["limitation_kinds"] == ["limited_evidence"]
        assert wire["limitations"]
        assert "observed" in wire["outcome"]["direction_label"].lower()
    finally:
        app.dependency_overrides.clear()
    await db.engine.dispose()
    with migration_url(db.url), pytest.raises(RuntimeError, match="populated"):
        command.downgrade(alembic_config(), "0036_offline_decisions")
    async with db.sessions() as session:
        revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
    assert revision == ScriptDirectory.from_config(alembic_config()).get_current_head()


async def _cutoff(db: MigrationDatabase) -> datetime:
    async with db.sessions() as session:
        value = await session.scalar(text("SELECT clock_timestamp()"))
    assert value is not None
    return value


async def _assert_no_evaluation(db: MigrationDatabase, decision_id: UUID) -> None:
    async with db.sessions() as session:
        count = await session.scalar(
            text("SELECT count(*) FROM decision_outcome_evaluations WHERE decision_id = :id"),
            {"id": decision_id},
        )
    assert count == 0


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tamper", ["variable", "metric", "horizon", "trial_count", "policy", "fingerprint"]
)
async def test_direct_sql_plan_tampering_cannot_become_canonical(
    isolated_migration_db: MigrationDatabase,
    tamper: str,
) -> None:
    db = isolated_migration_db
    creator, account, decision, _ = await _seed(db)
    await _direct_plan(
        db,
        creator,
        account,
        decision,
        variable="cta_presence" if tamper == "variable" else "hook_presence",
        metric="reach" if tamper == "metric" else "views",
        horizon="72h" if tamper == "horizon" else "24h",
        trial_count=5 if tamper == "trial_count" else 4,
        policy="changed-policy-v1" if tamper == "policy" else PLAN_POLICY,
        wrong_fingerprint=tamper == "fingerprint",
    )
    with pytest.raises(DecisionOutcomeError, match="execution differs from Decision protocol"):
        await DecisionOutcomeService(db.sessions).evaluate(decision, await _cutoff(db))
    await _assert_no_evaluation(db, decision)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", ["wrong_condition", "extra_trial", "missing_trial_number"])
async def test_direct_sql_trial_tampering_cannot_become_canonical(
    isolated_migration_db: MigrationDatabase,
    tamper: str,
) -> None:
    db = isolated_migration_db
    creator, account, decision, _ = await _seed(db)
    await _direct_plan(
        db,
        creator,
        account,
        decision,
        wrong_trial=tamper == "wrong_condition",
        extra_trial=tamper == "extra_trial",
        missing_trial_number=tamper == "missing_trial_number",
    )
    with pytest.raises(DecisionOutcomeError, match="stored trial"):
        await DecisionOutcomeService(db.sessions).evaluate(decision, await _cutoff(db))
    await _assert_no_evaluation(db, decision)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_direct_sql_foreign_content_link_is_rejected(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator, account, decision, _ = await _seed(db)
    _, trials = await _direct_plan(db, creator, account, decision)
    foreign_creator, foreign_account, _, _ = await _seed(db)
    published = await _cutoff(db)
    async with db.sessions.begin() as session:
        item = ContentItem(
            social_account_id=foreign_account,
            platform=SocialPlatform.INSTAGRAM,
            external_content_id="foreign-direct",
            kind=ContentKind.SHORT_VIDEO,
            published_at=published,
            raw_payload={},
            fetched_at=published,
        )
        session.add(item)
        await session.flush()
        await session.execute(
            text("""
            INSERT INTO decision_trial_publications (trial_id, content_item_id)
            VALUES (:trial_id, :content_id)
        """),
            {"trial_id": trials[0], "content_id": item.id},
        )
    assert foreign_creator != creator and foreign_account != account
    with pytest.raises(DecisionOutcomeError, match="published trial lineage mismatch"):
        await DecisionOutcomeService(db.sessions).evaluate(decision, await _cutoff(db))
    await _assert_no_evaluation(db, decision)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_direct_sql_pre_decision_publication_is_rejected(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator, account, decision, decision_available_at = await _seed(db)
    _, trials = await _direct_plan(db, creator, account, decision)
    published = decision_available_at - timedelta(hours=1)
    async with db.sessions.begin() as session:
        item = ContentItem(
            social_account_id=account,
            platform=SocialPlatform.INSTAGRAM,
            external_content_id="pre-decision-direct",
            kind=ContentKind.SHORT_VIDEO,
            published_at=published,
            raw_payload={},
            fetched_at=published,
        )
        session.add(item)
        await session.flush()
        await session.execute(
            text("""
            INSERT INTO decision_trial_publications (trial_id, content_item_id)
            VALUES (:trial_id, :content_id)
        """),
            {"trial_id": trials[0], "content_id": item.id},
        )
    with pytest.raises(DecisionOutcomeError, match="published trial lineage mismatch"):
        await DecisionOutcomeService(db.sessions).evaluate(decision, await _cutoff(db))
    await _assert_no_evaluation(db, decision)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_unlinked_matching_content_is_not_a_trial(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator, account, decision, older = await _seed(db)
    await _direct_plan(db, creator, account, decision)
    published = older + timedelta(hours=1)
    async with db.sessions.begin() as session:
        session.add(
            ContentItem(
                social_account_id=account,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id="unlinked",
                kind=ContentKind.SHORT_VIDEO,
                published_at=published,
                raw_payload={},
                fetched_at=published,
            )
        )
    result = await DecisionOutcomeService(db.sessions).evaluate(decision, await _cutoff(db))
    assert result.lifecycle_status == OutcomeStatus.PENDING_PUBLICATION
    assert result.trial_outcomes == ()
    await _assert_no_evaluation(db, decision)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_direct_sql_rejected_disposition_does_not_authorize_execution(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator, account, decision, _ = await _seed(db)
    await _direct_plan(
        db, creator, account, decision, disposition_status=DispositionStatus.REJECTED
    )
    with pytest.raises(DecisionOutcomeError, match="execution differs from Decision protocol"):
        await DecisionOutcomeService(db.sessions).evaluate(decision, await _cutoff(db))
    await _assert_no_evaluation(db, decision)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_empty_0037_downgrade_and_fresh_upgrade_has_provenance_guards(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    await db.engine.dispose()
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0036_offline_decisions")
        command.upgrade(alembic_config(), "0037_decision_outcomes")
    async with db.sessions() as session:
        revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
        column = await session.scalar(
            text("""
            SELECT count(*) FROM information_schema.columns
            WHERE table_name = 'decision_evaluation_sources'
              AND column_name = 'published_at' AND is_nullable = 'NO'
        """)
        )
        guards = (
            (
                await session.execute(
                    text("""
            SELECT tgname FROM pg_trigger
            WHERE tgrelid IN ('decision_evaluation_sources'::regclass,
                              'decision_outcome_evaluations'::regclass)
              AND tgname IN ('decision_evaluation_sources_insert_guard',
                             'decision_outcome_evaluations_source_guard')
            ORDER BY tgname
        """)
                )
            )
            .scalars()
            .all()
        )
    assert revision == "0037_decision_outcomes"
    assert column == 1
    assert guards == [
        "decision_evaluation_sources_insert_guard",
        "decision_outcome_evaluations_source_guard",
    ]
