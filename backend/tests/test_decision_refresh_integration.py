"""Stage 16F: real PostgreSQL canonical handoff, inference fencing, and replay."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.content.datasets import canonical_bytes
from app.content.models import (
    ContentItem,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
    MetricSnapshot,
)
from app.decision.context import DecisionContextV1, RoutingStatus
from app.decision.decision import DecisionStatus, Producer
from app.decision.refresh import (
    DECISION_REFRESH_REQUESTED,
    DecisionRefreshBusy,
    DecisionRefreshInput,
    RefreshReadiness,
    RefreshStatus,
    StaleDecisionRefresh,
)
from app.infrastructure.persistence.creator_decision_views import GetCreatorDecisionView
from app.infrastructure.persistence.decision_outcomes import DecisionOutcomeService
from app.infrastructure.persistence.decision_refresh import (
    CURRENT_INPUT_SQL,
    DecisionRefresh,
    DispatchDecisionRefresh,
    PrepareCurrentDecisionRefresh,
    current_inputs,
    ensure_current_decision_refresh,
)
from app.infrastructure.persistence.decisions import DecisionRow, SqlAlchemyDecisionRepository
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.persistence.social_content import (
    SqlAlchemyMetricSnapshotRepository,
    SqlAlchemyProviderPayloadRepository,
)
from app.social.application.dtos import NormalizedMetricSnapshot, ProviderPayloadInput
from app.social.models import SocialPlatform
from app.workflows.outbox import ContentPageSyncOutboxDispatcher
from test_creator_workspace_integration import mock_mode as mock_mode
from test_creator_workspace_integration import reader
from test_decision_v1 import output
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_representation_assembly_integration import NoProviderWork, dispatcher, ready, source

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class DeterministicProvider:
    """Existing Stage 12 output fixtures, applied to the actual pinned context."""

    producer = Producer(provider="fake", model="fixture", runtime="fixture")

    def __init__(self, db: MigrationDatabase, *, abstain: bool = False, invalid: bool = False):
        self.db = db
        self.abstain = abstain
        self.invalid = invalid
        self.calls = 0
        self.entered = asyncio.Event()
        self.release: asyncio.Event | None = None
        self.contexts: list[DecisionContextV1] = []
        self.transient = False

    async def generate(self, context_json: str, repair_error: str | None = None) -> str:
        self.calls += 1
        self.entered.set()
        if self.transient:
            self.transient = False
            raise ConnectionError("safe test transport interruption")
        if self.release is not None:
            await self.release.wait()
        # The advisory connection must be idle, never idle in transaction.
        async with self.db.sessions() as session:
            assert not await session.scalar(
                text("""
              SELECT EXISTS(SELECT 1 FROM pg_stat_activity
              WHERE datname = current_database() AND state = 'idle in transaction')
            """)
            )
            rows = (await session.scalars(select(DecisionRefresh))).all()
        fingerprint = json.loads(context_json)["context_fingerprint"]
        contexts = [
            DecisionContextV1.model_validate_json(row.context_json)
            for row in rows
            if row.context_json is not None
        ]
        ctx = next(ctx for ctx in contexts if ctx.context_fingerprint == fingerprint)
        self.contexts.append(ctx)
        if self.invalid:
            return "{}"
        status = (
            DecisionStatus.ABSTAIN
            if self.abstain
            else DecisionStatus.GENERIC_IDEATION
            if ctx.routing_status == RoutingStatus.GENERIC_ONLY
            else DecisionStatus.WEAK_EVIDENCE_EXPERIMENT
        )
        result = output(ctx, status)
        from app.decision.decision import Uncertainty, UncertaintyKind

        extra: list[Uncertainty] = []
        if result.context_bounds.context_is_bounded:
            extra.append(Uncertainty(kind=UncertaintyKind.OMITTED_CONTEXT))
        if (
            ctx.evidence_quality.semantic_count
            and result.context_bounds.semantic_validation_status.value == "unmeasured"
        ):
            extra.append(Uncertainty(kind=UncertaintyKind.SEMANTIC_UNMEASURED))
        if result.context_bounds.contradictory_associations:
            extra.append(Uncertainty(kind=UncertaintyKind.CONTRADICTION))
        result = result.model_copy(update={"uncertainties": (*result.uncertainties, *extra)})
        return result.model_dump_json()


def refresh_dispatcher(
    db: MigrationDatabase, provider: DeterministicProvider, *, ttl: timedelta = timedelta(minutes=2)
):
    return ContentPageSyncOutboxDispatcher(
        NoProviderWork(),
        session_factory=db.sessions,
        decision_refresh=DispatchDecisionRefresh(db.sessions, provider),
        claim_ttl=ttl,
    )


async def assembled(db: MigrationDatabase):
    actor, account, asset_id, item_id = await source(db)
    await ready(db, asset_id)
    assert await dispatcher(db).dispatch_once()
    return actor, account, asset_id, item_id


async def decisions(db: MigrationDatabase):
    async with db.sessions() as session:
        return list(
            (await session.scalars(select(DecisionRow).order_by(DecisionRow.available_at))).all()
        )


async def metric(
    db: MigrationDatabase,
    item_id: UUID,
    value: int = 120,
    *,
    future: bool = False,
    future_seconds: int = 86400,
    name: str = "views",
    offset_minutes: int = 0,
    horizon_hours: int = 24,
):
    async with db.sessions.begin() as session:
        item = await session.get(ContentItem, item_id)
        assert item is not None and item.published_at is not None
        now = datetime.now(UTC)
        fetched = now + timedelta(seconds=future_seconds) if future else now
        payload_data = ProviderPayloadInput(
            provider="instagram",
            resource_type="metrics",
            external_id=str(item.id),
            payload={"synthetic": True, name: value},
            fetched_at=fetched,
            provider_api_version="synthetic-stage16f",
            payload_sha256=sha256(canonical_bytes({"synthetic": True, name: value})).hexdigest(),
        )
        payload = await SqlAlchemyProviderPayloadRepository(session).create(
            payload_data, item.social_account_id, item.id
        )
        return await SqlAlchemyMetricSnapshotRepository(session).create(
            item.id,
            payload.id,
            NormalizedMetricSnapshot(
                metric_name=name,
                metric_value=Decimal(value),
                observed_at=item.published_at
                + timedelta(hours=horizon_hours, minutes=offset_minutes),
                fetched_at=fetched,
                provider_payload=payload_data,
            ),
        )


async def history(db: MigrationDatabase, account: UUID, target_id: UUID):
    async with db.sessions() as session:
        target = await session.get(ContentItem, target_id)
        assert target and target.published_at
        published = target.published_at
    for index in range(5):
        async with db.sessions.begin() as session:
            item = ContentItem(
                social_account_id=account,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(uuid4()),
                kind="short_video",
                raw_payload={},
                published_at=published - timedelta(days=index + 1),
                fetched_at=datetime.now(UTC),
            )
            session.add(item)
            await session.flush()
            item_id = item.id
        await metric(db, item_id, 100 + index)


async def test_representation_handoff_duplicate_and_crash_before_dispatch(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    async with db.sessions() as session:
        intent = await session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
        )
        assert intent and intent.dispatched_at is None
    assert not await decisions(db)  # process can stop here; handoff is already committed
    provider = DeterministicProvider(db)
    assert await refresh_dispatcher(db, provider).dispatch_once()
    (result,) = await decisions(db)
    assert result.status == "generic_ideation"  # no personalized evidence invented
    projection = await reader(db).execute(actor)
    assert projection.results.decision
    assert projection.results.decision.decision_id == result.decision_id
    for _ in range(8):
        async with db.sessions.begin() as session:
            await ensure_current_decision_refresh(session, item_id)
    assert await refresh_dispatcher(db, provider).dispatch_once()
    assert len(await decisions(db)) == 1 and provider.calls == 1
    replay = await DispatchDecisionRefresh(db.sessions, provider).start(
        DecisionRefreshInput(account_id=account)
    )
    assert replay.status == RefreshStatus.NO_CHANGE and replay.decision_id == result.decision_id
    async with db.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
            )
            == 1
        )


@pytest.mark.parametrize("abstain", [False, True])
async def test_insufficient_evidence_and_abstention_are_terminal(
    isolated_migration_db: MigrationDatabase, abstain: bool
):
    db = isolated_migration_db
    actor, _, _, _ = await assembled(db)
    provider = DeterministicProvider(db, abstain=abstain)
    assert (await reader(db).execute(actor)).results.decision_preparing
    assert await refresh_dispatcher(db, provider).dispatch_once()
    projection = await reader(db).execute(actor)
    assert projection.poll_after_seconds is None
    assert not projection.results.decision_preparing
    assert projection.results.decision
    assert projection.results.decision.canonical_status == (
        "abstain" if abstain else "generic_ideation"
    )
    assert provider.contexts[0].routing_status == RoutingStatus.GENERIC_ONLY
    assert len(await decisions(db)) == 1


@pytest.mark.parametrize("future", [False, True])
async def test_metric_arrival_refreshes_using_exact_as_of_sources(
    isolated_migration_db: MigrationDatabase, future: bool
):
    db = isolated_migration_db
    _, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    provider = DeterministicProvider(db)
    assert await refresh_dispatcher(db, provider).dispatch_once()
    assert (await decisions(db))[0].status == "generic_ideation"
    snapshot = await metric(db, item_id, future=future)
    assert await refresh_dispatcher(db, provider).dispatch_once()
    rows = await decisions(db)
    assert len(rows) == (1 if future else 2)
    assert rows[-1].status == ("generic_ideation" if future else "weak_evidence_experiment")
    contexts = [DecisionContextV1.model_validate_json(row.context_json) for row in rows]
    assert contexts[0].performance_evidence == ()
    if future:
        assert contexts[-1].performance_evidence == ()
        assert provider.calls == 1
        # Identical prepared artifacts preserve the claim and its durable wakeup.
        assert not await refresh_dispatcher(db, provider).dispatch_once()
        async with db.sessions() as session:
            intent = await session.scalar(
                select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
            )
            assert (
                intent and intent.dispatched_at is None and intent.available_at > datetime.now(UTC)
            )
    else:
        assert Decimal(contexts[-1].performance_evidence[0].target_value) == Decimal(120)
        async with db.sessions() as session:
            assert await session.get(MetricSnapshot, snapshot.id)
        assert rows[0].context_json != rows[-1].context_json


async def test_new_representation_creates_immutable_lineage_and_hides_old_current(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    actor, account, asset_id, _ = await assembled(db)
    provider = DeterministicProvider(db)
    assert await refresh_dispatcher(db, provider).dispatch_once()
    old = (await decisions(db))[0]
    from dataclasses import replace

    from app.infrastructure.persistence.media_analysis_artifacts import (
        SqlAlchemyMediaAnalysisRepository,
    )
    from test_media_analysis_artifacts_integration import audio_input

    async with db.sessions.begin() as session:
        await SqlAlchemyMediaAnalysisRepository(session).persist_audio(
            replace(audio_input(asset_id), config_version="first-audio-samples-silence-50db-0.25s")
        )
    assert await dispatcher(db).dispatch_once()
    assert (await reader(db).execute(actor)).results.decision is None
    assert await refresh_dispatcher(db, provider).dispatch_once()
    rows = await decisions(db)
    assert len(rows) == 2 and rows[0].context_json == old.context_json
    current = await GetCreatorDecisionView(db.sessions).current(
        actor.creator_id, account, datetime.now(UTC)
    )
    assert current.decision and current.decision.decision_id == rows[-1].decision_id


async def test_source_replacement_during_inference_cannot_publish_a(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    provider = DeterministicProvider(db)
    provider.release = asyncio.Event()
    task = asyncio.create_task(
        DispatchDecisionRefresh(db.sessions, provider).start(
            DecisionRefreshInput(account_id=account)
        )
    )
    await asyncio.wait_for(provider.entered.wait(), 10)
    async with db.sessions.begin() as session:
        session.add(
            ContentMediaAsset(
                content_item_id=item_id,
                media_kind=ContentMediaKind.VIDEO,
                sha256="b" * 64,
                acquisition_state="stored",
                storage_key="synthetic/B",
                byte_size=1,
                content_type="video/mp4",
                created_at=datetime.now(UTC) + timedelta(seconds=1),
            )
        )
    provider.release.set()
    with pytest.raises(StaleDecisionRefresh):
        await task
    assert not await decisions(db)
    assert (await reader(db).execute(actor)).results.decision is None
    assert (
        await DispatchDecisionRefresh(db.sessions, provider).start(
            DecisionRefreshInput(account_id=account)
        )
    ).status == RefreshStatus.NOT_READY


async def test_two_content_completion_and_creator_serialization(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    _, account, first_asset, _ = await source(db)
    async with db.sessions() as session:
        asset = await session.scalar(
            select(ContentMediaAsset).where(ContentMediaAsset.sha256.is_(None)).limit(1)
        )
        assert asset
        asset_id = asset.id
    async with db.sessions.begin() as session:
        asset = await session.get(ContentMediaAsset, asset_id)
        assert asset
        asset.sha256, asset.acquisition_state = "a" * 64, ContentMediaAcquisitionState.STORED
        asset.storage_key, asset.byte_size, asset.content_type = "synthetic/second", 1, "video/mp4"
    await asyncio.gather(ready(db, first_asset), ready(db, asset_id))
    assert await dispatcher(db).dispatch_once()
    assert await dispatcher(db).dispatch_once()
    provider = DeterministicProvider(db)
    provider.release = asyncio.Event()
    service = DispatchDecisionRefresh(db.sessions, provider)
    task = asyncio.create_task(service.start(DecisionRefreshInput(account_id=account)))
    await asyncio.wait_for(provider.entered.wait(), 10)
    with pytest.raises(DecisionRefreshBusy):
        await service.start(DecisionRefreshInput(account_id=account))
    provider.release.set()
    assert (await task).status == RefreshStatus.COMPLETED
    assert len(await decisions(db)) == 1
    assert provider.contexts[0].evidence_quality.represented_count == 2


@pytest.mark.parametrize("new_fact", [False, True])
async def test_lease_expiry_ack_loss_and_new_fact_in_ack_gap(
    isolated_migration_db: MigrationDatabase,
    new_fact: bool,
):
    db = isolated_migration_db
    _, account, _, item_id = await assembled(db)
    provider = DeterministicProvider(db)
    crashed = refresh_dispatcher(db, provider, ttl=timedelta(seconds=-1))
    claimed = await crashed._claim_next()  # pyright: ignore[reportPrivateUsage]
    assert claimed
    # Claim committed then process dies, before any inference.
    resumed = refresh_dispatcher(db, provider)
    claimed = await resumed._claim_next()  # pyright: ignore[reportPrivateUsage]
    assert claimed
    await DispatchDecisionRefresh(db.sessions, provider).start(
        DecisionRefreshInput(account_id=account)
    )
    # Result committed but ack lost. New fact invalidates that ack token atomically.
    if new_fact:
        await history(db, account, item_id)
        await metric(db, item_id)
        await resumed._mark_dispatched(claimed)  # pyright: ignore[reportPrivateUsage]
    else:
        async with db.sessions.begin() as session:
            await session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.id == claimed.id)
                .values(claimed_until=datetime.now(UTC) - timedelta(seconds=1))
            )
    async with db.sessions() as session:
        intent = await session.get(OutboxEvent, claimed.id)
        assert intent and intent.dispatched_at is None
    assert await resumed.dispatch_once()
    assert len(await decisions(db)) == (2 if new_fact else 1)
    assert provider.calls == (2 if new_fact else 1)
    assert (
        await DispatchDecisionRefresh(db.sessions, provider).start(
            DecisionRefreshInput(account_id=account)
        )
    ).status == RefreshStatus.NO_CHANGE


@pytest.mark.parametrize("invalid", [False, True])
async def test_transient_retry_and_deterministic_invalid_parking(
    isolated_migration_db: MigrationDatabase, invalid: bool
):
    db = isolated_migration_db
    actor, _, _, _ = await assembled(db)
    provider = DeterministicProvider(db, invalid=invalid)
    provider.transient = not invalid
    local = refresh_dispatcher(db, provider)
    assert not await local.dispatch_once()
    assert not await decisions(db)
    async with db.sessions() as session:
        event = await session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
        )
        assert event and event.last_error
        error = event.last_error
        assert "{}" not in error and "safe test" not in error
    if invalid:
        assert error == "permanent:invalid_decision_context_or_output"
        assert provider.calls == 2
        assert not (await reader(db).execute(actor)).results.decision_preparing
        assert not await local.dispatch_once()
    else:
        async with db.sessions.begin() as session:
            await session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
                .values(available_at=func.clock_timestamp())
            )
        assert await local.dispatch_once()
        assert provider.calls == 2 and len(await decisions(db)) == 1


async def test_active_experiment_retains_accepted_decision_and_trials(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    actor, account, asset_id, item_id = await assembled(db)
    await history(db, account, item_id)
    await metric(db, item_id)
    provider = DeterministicProvider(db)
    assert await refresh_dispatcher(db, provider).dispatch_once()
    (old,) = await decisions(db)
    views = GetCreatorDecisionView(db.sessions)
    from app.decision.outcome import DispositionStatus, ProtocolStatus

    accepted = await views.dispose(
        old.decision_id, actor.creator_id, account, DispositionStatus.ACCEPTED, datetime.now(UTC)
    )
    assert accepted.execution_id
    original_trials = accepted.trials
    from dataclasses import replace

    from app.infrastructure.persistence.media_analysis_artifacts import (
        SqlAlchemyMediaAnalysisRepository,
    )
    from test_media_analysis_artifacts_integration import audio_input

    async with db.sessions.begin() as session:
        await SqlAlchemyMediaAnalysisRepository(session).persist_audio(
            replace(audio_input(asset_id), config_version="first-audio-samples-silence-50db-0.25s")
        )
        await ensure_current_decision_refresh(session, item_id)
    assert await dispatcher(db).dispatch_once()
    assert await refresh_dispatcher(db, provider).dispatch_once()
    assert len(await decisions(db)) == 1 and provider.calls == 1
    current = await views.current(actor.creator_id, account, datetime.now(UTC))
    assert current.decision and current.decision.trials == original_trials
    await DecisionOutcomeService(db.sessions).record_deviation(
        accepted.execution_id,
        actor.creator_id,
        ProtocolStatus.ABANDONED,
        "creator ended synthetic experiment",
    )
    assert await refresh_dispatcher(db, provider).dispatch_once()
    # The newer inputs become a new proposal only after the creator ends execution.
    assert len(await decisions(db)) == 2
    latest = await views.current(actor.creator_id, account, datetime.now(UTC))
    assert latest.decision and latest.decision.disposition is None
    assert latest.decision.execution_id is None
    historical = await views.detail(old.decision_id, actor.creator_id, account, datetime.now(UTC))
    assert historical.trials == original_trials and historical.execution_id == accepted.execution_id


async def test_read_only_cross_creator_and_query_plan(isolated_migration_db: MigrationDatabase):
    db = isolated_migration_db
    actor, account, _, _ = await assembled(db)
    before = await decisions(db)
    await reader(db).execute(actor)
    assert await decisions(db) == before
    async with db.sessions() as session:
        fingerprint, _ = await current_inputs(session, account)
        assert len(fingerprint) == 64
        plan = (
            (await session.execute(text("EXPLAIN " + CURRENT_INPUT_SQL), {"account": account}))
            .scalars()
            .all()
        )
        assert plan and any("Limit" in row for row in plan)
    assert (
        await DispatchDecisionRefresh(db.sessions, DeterministicProvider(db)).start(
            DecisionRefreshInput(account_id=uuid4())
        )
    ).status == RefreshStatus.NOT_READY
    assert (
        await GetCreatorDecisionView(db.sessions).current(uuid4(), account, datetime.now(UTC))
    ).decision is None


async def test_refresh_context_is_pinned_before_provider_and_manual_identical_reused(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    _, account, _, _ = await assembled(db)
    provider = DeterministicProvider(db)
    prepared = await PrepareCurrentDecisionRefresh(db.sessions, provider.producer).prepare(account)
    assert isinstance(prepared, DecisionContextV1)
    # Existing manual request with this exact sealed context remains compatible.
    from app.decision.generate import GenerateDecision

    manual = await GenerateDecision(provider, SqlAlchemyDecisionRepository(db.sessions))(prepared)
    result = await DispatchDecisionRefresh(db.sessions, provider).start(
        DecisionRefreshInput(account_id=account)
    )
    # A replay must recognize an already persisted identical context before inference.
    assert result.decision_id == manual.decision_id
    assert len(await decisions(db)) == 1 and provider.calls == 1


async def test_late_old_optional_assembly_cannot_resurrect_representation_a(
    isolated_migration_db: MigrationDatabase,
):
    from dataclasses import replace

    from app.infrastructure.persistence.media_analysis_artifacts import (
        SqlAlchemyMediaAnalysisRepository,
    )
    from app.infrastructure.persistence.representation_assembly import (
        DispatchRepresentationAssembly,
    )
    from test_media_analysis_artifacts_integration import audio_input
    from test_representation_assembly_integration import intents

    db = isolated_migration_db
    actor, account, asset_id, _ = await source(db)
    await ready(db, asset_id)
    (a,) = await intents(db)
    async with db.sessions.begin() as session:
        await SqlAlchemyMediaAnalysisRepository(session).persist_audio(
            replace(audio_input(asset_id), config_version="first-audio-samples-silence-50db-0.25s")
        )
    a, b = await intents(db)
    assembly = DispatchRepresentationAssembly(db.sessions)
    new = await assembly.start(b)
    late_old = await assembly.start(a)
    assert new.representation_id != late_old.representation_id
    provider = DeterministicProvider(db)
    assert (
        await DispatchDecisionRefresh(db.sessions, provider).start(
            DecisionRefreshInput(account_id=account)
        )
    ).status == RefreshStatus.COMPLETED
    refs = [
        row.representation_ref.id
        for row in provider.contexts[0].recent_content
        if row.representation_ref
    ]
    assert refs == [new.representation_id]
    from app.infrastructure.persistence.decision_context import (
        SqlAlchemyDecisionContextReadRepository,
    )

    automatic_context = provider.contexts[0]
    manual_context = await SqlAlchemyDecisionContextReadRepository(db.sessions).read_context(
        creator_id=actor.creator_id,
        social_account_id=account,
        decision_at=automatic_context.decision_at,
    )
    assert manual_context.canonical_json() == automatic_context.canonical_json()
    current = await GetCreatorDecisionView(db.sessions).current(
        actor.creator_id, account, datetime.now(UTC)
    )
    assert current.decision and current.decision.decision_id == (await decisions(db))[0].decision_id


async def test_unselected_metric_arrival_is_no_change(isolated_migration_db: MigrationDatabase):
    db = isolated_migration_db
    _, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    await metric(db, item_id)
    provider = DeterministicProvider(db)
    local = refresh_dispatcher(db, provider)
    assert await local.dispatch_once()
    old = (await decisions(db))[0]
    await metric(db, item_id, 180, offset_minutes=1)
    assert await local.dispatch_once()
    assert provider.calls == 1
    assert (await decisions(db))[0].decision_id == old.decision_id


async def test_large_account_refuses_whole_scope_without_partial_cohort(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    _, account, _, item_id = await assembled(db)
    async with db.sessions.begin() as session:
        session.add_all(
            [
                ContentItem(
                    social_account_id=account,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=str(uuid4()),
                    kind="short_video",
                    raw_payload={},
                    published_at=datetime(2020, 1, 1, tzinfo=UTC),
                    fetched_at=datetime.now(UTC),
                )
                for _ in range(47)
            ]
        )
        await session.flush()
        await ensure_current_decision_refresh(session, item_id)
    provider = DeterministicProvider(db)
    result = await DispatchDecisionRefresh(db.sessions, provider).start(
        DecisionRefreshInput(account_id=account)
    )
    assert result.status == RefreshStatus.NOT_READY
    assert result.readiness == RefreshReadiness.ACCOUNT_SCOPE_TOO_LARGE
    assert provider.calls == 0 and not await decisions(db)


async def test_representation_and_refresh_handoff_roll_back_together(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
):
    from app.infrastructure.persistence import decision_refresh

    db = isolated_migration_db
    _, _, asset_id, _ = await source(db)
    await ready(db, asset_id)
    original = decision_refresh.ensure_current_decision_refresh

    async def crash(session: AsyncSession, item_id: UUID) -> None:
        await original(session, item_id)
        raise ConnectionError("crash before canonical commit")

    monkeypatch.setattr(decision_refresh, "ensure_current_decision_refresh", crash)
    assert not await dispatcher(db).dispatch_once()
    from app.content.models import ContentRepresentation

    async with db.sessions() as session:
        assert not await session.scalar(select(ContentRepresentation.id))
        intent = await session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
        )
        assert intent and intent.dispatched_at is not None
    monkeypatch.setattr(decision_refresh, "ensure_current_decision_refresh", original)
    async with db.sessions.begin() as session:
        await session.execute(update(OutboxEvent).values(available_at=func.clock_timestamp()))
    assert await dispatcher(db).dispatch_once()
    assert await refresh_dispatcher(db, DeterministicProvider(db)).dispatch_once()
    assert len(await decisions(db)) == 1


async def test_cross_creator_isolation_does_not_serialize_globally(
    isolated_migration_db: MigrationDatabase,
):
    from app.creators.models import Creator
    from app.social.models import SocialAccount

    db = isolated_migration_db
    _, first_account, _, _ = await assembled(db)
    async with db.sessions.begin() as session:
        creator = Creator(display_name="Isolated creator")
        session.add(creator)
        await session.flush()
        account = SocialAccount(
            creator_id=creator.id,
            platform=SocialPlatform.INSTAGRAM,
            external_account_id=str(uuid4()),
            raw_payload={},
            fetched_at=datetime.now(UTC),
        )
        session.add(account)
        await session.flush()
        item = ContentItem(
            social_account_id=account.id,
            platform=SocialPlatform.INSTAGRAM,
            external_content_id=str(uuid4()),
            kind="short_video",
            raw_payload={},
            published_at=datetime.now(UTC) - timedelta(days=2),
            fetched_at=datetime.now(UTC),
        )
        session.add(item)
        await session.flush()
        asset = ContentMediaAsset(
            content_item_id=item.id,
            media_kind=ContentMediaKind.VIDEO,
            sha256="a" * 64,
            acquisition_state="stored",
            storage_key="synthetic/isolated",
            byte_size=1,
            content_type="video/mp4",
        )
        session.add(asset)
        await session.flush()
        second_account, second_creator, second_asset = account.id, creator.id, asset.id
    await ready(db, second_asset)
    assert await dispatcher(db).dispatch_once()
    first = DeterministicProvider(db)
    first.release = asyncio.Event()
    task = asyncio.create_task(
        DispatchDecisionRefresh(db.sessions, first).start(
            DecisionRefreshInput(account_id=first_account)
        )
    )
    try:
        await asyncio.wait_for(first.entered.wait(), 10)
        second = DeterministicProvider(db)
        result = await DispatchDecisionRefresh(db.sessions, second).start(
            DecisionRefreshInput(account_id=second_account)
        )
        assert result.status == RefreshStatus.COMPLETED
        assert second.contexts[0].creator_scope.creator_id == second_creator
        assert len(second.contexts[0].recent_content) == 1
        assert second.contexts[0].performance_evidence == ()
    finally:
        first.release.set()
        await task
    assert len(await decisions(db)) == 2


@pytest.mark.parametrize("explicit_producer", [False, True])
async def test_bounded_context_matches_manual_semantics_and_human_label_counts(
    isolated_migration_db: MigrationDatabase,
    explicit_producer: bool,
):
    from app.analytics.content_performance_associations import SemanticFeature
    from app.content.models import (
        ContentSemanticAnnotation,
        SemanticHumanLabel,
    )
    from app.content.semantic_annotations import SemanticAnnotationPayloadV1
    from app.infrastructure.persistence.content_performance_associations import (
        BuildContentPerformanceAssociation,
    )
    from app.infrastructure.persistence.decision_context import (
        SqlAlchemyDecisionContextReadRepository,
    )
    from test_content_performance_associations_integration import PRODUCER, definition, seed

    db = isolated_migration_db
    creator, account, _ = await seed(db, end=15)
    await BuildContentPerformanceAssociation(db.sessions).execute(
        definition(creator, account, SemanticFeature.HOOK_PRESENT)
    )
    async with db.sessions.begin() as session:
        annotation = await session.scalar(select(ContentSemanticAnnotation).limit(1))
        assert annotation
        # Multiple canonical reviewer rows must retain their exact disagreement count.
        original_hook = SemanticAnnotationPayloadV1.model_validate(annotation.payload).hook.present
        for index in range(2):
            session.add(
                SemanticHumanLabel(
                    id=uuid4(),
                    representation_id=annotation.representation_id,
                    annotation_id=None,
                    fingerprint=sha256(f"label-{index}".encode()).hexdigest(),
                    field="hook.present",
                    label=str(not original_hook).lower(),
                    reviewer_id=f"reviewer-{index}",
                    notes="synthetic review",
                    schema_version=1,
                )
            )
    cutoff = datetime(2030, 1, 1, tzinfo=UTC)
    provider = DeterministicProvider(db)
    automatic = await PrepareCurrentDecisionRefresh(
        db.sessions, provider.producer, cutoff=cutoff
    ).prepare(account)
    assert isinstance(automatic, DecisionContextV1)
    manual = await SqlAlchemyDecisionContextReadRepository(db.sessions).read_context(
        creator_id=creator,
        social_account_id=account,
        decision_at=cutoff,
        semantic_producer=PRODUCER if explicit_producer else None,
    )
    bounded = automatic
    assert bounded.canonical_json() == manual.canonical_json()
    assert bounded.evidence_quality.semantic_label_disagreement_count == 2


@pytest.mark.parametrize("abstain", [False, True])
async def test_accepted_non_experiment_does_not_block_future_refresh(
    isolated_migration_db: MigrationDatabase, abstain: bool
):
    from app.decision.outcome import DispositionStatus
    from app.infrastructure.persistence.decision_refresh import active_experiment

    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    provider = DeterministicProvider(db, abstain=abstain)
    local = refresh_dispatcher(db, provider)
    assert await local.dispatch_once()
    old = (await decisions(db))[0]
    assert old.status in {"generic_ideation", "abstain"}
    await DecisionOutcomeService(db.sessions).record_disposition(
        old.decision_id, actor.creator_id, account, DispositionStatus.ACCEPTED
    )
    async with db.sessions() as session:
        assert not await active_experiment(session, actor.creator_id, account)
    await history(db, account, item_id)
    await metric(db, item_id)
    assert await local.dispatch_once()
    assert provider.calls == 2 and len(await decisions(db)) == 2


async def test_unrelated_active_d1_never_exempts_stale_d2(
    isolated_migration_db: MigrationDatabase,
):
    from dataclasses import replace

    from app.decision.outcome import DispositionStatus
    from app.infrastructure.persistence.decision_refresh import active_experiment
    from app.infrastructure.persistence.media_analysis_artifacts import (
        SqlAlchemyMediaAnalysisRepository,
    )
    from test_media_analysis_artifacts_integration import audio_input

    db = isolated_migration_db
    actor, account, asset_id, item_id = await assembled(db)
    await history(db, account, item_id)
    await metric(db, item_id)
    provider = DeterministicProvider(db)
    local = refresh_dispatcher(db, provider)
    assert await local.dispatch_once()
    d1 = (await decisions(db))[0]
    await metric(db, item_id, name="likes")
    async with db.sessions() as session:
        baseline_ids = tuple(
            (
                await session.scalars(
                    select(ContentItem.id).where(
                        ContentItem.social_account_id == account, ContentItem.id != item_id
                    )
                )
            ).all()
        )
    for identity in baseline_ids:
        await metric(db, identity, 100, name="likes")
    assert await local.dispatch_once()
    d2 = (await decisions(db))[-1]
    assert d1.decision_id != d2.decision_id
    views = GetCreatorDecisionView(db.sessions)
    accepted = await views.dispose(
        d1.decision_id, actor.creator_id, account, DispositionStatus.ACCEPTED, datetime.now(UTC)
    )
    assert accepted.execution_id
    async with db.sessions.begin() as session:
        await SqlAlchemyMediaAnalysisRepository(session).persist_audio(
            replace(audio_input(asset_id), config_version="first-audio-samples-silence-50db-0.25s")
        )
    assert await dispatcher(db).dispatch_once()
    assert (await views.current(actor.creator_id, account, datetime.now(UTC))).decision is None
    historical = await views.detail(d1.decision_id, actor.creator_id, account, datetime.now(UTC))
    assert historical.execution_id == accepted.execution_id and historical.trials == accepted.trials
    async with db.sessions() as session:
        assert await active_experiment(
            session, actor.creator_id, account, decision_id=d1.decision_id
        )
        assert not await active_experiment(
            session, actor.creator_id, account, decision_id=d2.decision_id
        )


async def test_every_existing_stage10_metric_and_manual_evidence_is_selected(
    isolated_migration_db: MigrationDatabase,
):
    from app.analytics.comparable_measurements import ComparableRawMetric
    from app.analytics.comparable_performance import SUPPORTED_DERIVED_METRICS
    from app.analytics.metric_horizons import MetricHorizon
    from app.content.models import ComparablePerformanceEvidence
    from app.infrastructure.persistence.comparable_performance import (
        BuildComparablePerformanceEvidence,
    )
    from app.infrastructure.persistence.decision_context import (
        SqlAlchemyDecisionContextReadRepository,
    )

    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    await metric(db, item_id)
    provider = DeterministicProvider(db)
    local = refresh_dispatcher(db, provider)
    assert await local.dispatch_once()
    old = provider.contexts[-1]
    async with db.sessions() as session:
        identities = tuple(
            (
                await session.scalars(
                    select(ContentItem.id).where(ContentItem.social_account_id == account)
                )
            ).all()
        )
    for identity in identities:
        await metric(db, identity, 50, name="likes")
    # Explicit manual artifact persistence itself is a canonical downstream trigger.
    likes = await BuildComparablePerformanceEvidence(db.sessions).execute(
        creator_id=actor.creator_id,
        content_item_id=item_id,
        metric=ComparableRawMetric.LIKES,
        horizon=MetricHorizon.HOURS_24,
    )
    assert isinstance(likes, ComparablePerformanceEvidence)
    assert await local.dispatch_once()
    assert provider.calls == 2
    likes_context = provider.contexts[-1]
    assert any(
        row.metric == ComparableRawMetric.LIKES for row in likes_context.performance_evidence
    )
    assert old.context_fingerprint != likes_context.context_fingerprint
    manual = await SqlAlchemyDecisionContextReadRepository(db.sessions).read_context(
        creator_id=actor.creator_id,
        social_account_id=account,
        decision_at=likes_context.decision_at,
    )
    assert manual.canonical_json() == likes_context.canonical_json()
    for _ in range(3):
        async with db.sessions.begin() as session:
            await ensure_current_decision_refresh(session, item_id)
        assert await local.dispatch_once()
    assert provider.calls == 2
    # All other Stage 10 raw types and supported coherent derived types, not only likes.
    for identity in identities:
        for name in ComparableRawMetric:
            if name not in {ComparableRawMetric.VIEWS, ComparableRawMetric.LIKES}:
                await metric(db, identity, 50, name=name.value)
    assert await local.dispatch_once()
    ctx = provider.contexts[-1]
    supported = set(ComparableRawMetric) | set(SUPPORTED_DERIVED_METRICS)
    assert {row.metric for row in ctx.performance_evidence} == set(sorted(supported)[:10])
    manual = await SqlAlchemyDecisionContextReadRepository(db.sessions).read_context(
        creator_id=actor.creator_id, social_account_id=account, decision_at=ctx.decision_at
    )
    assert manual.canonical_json() == ctx.canonical_json()
    assert provider.calls == 3


async def test_irrelevant_evidence_does_not_change_selected_identity_or_infer(
    isolated_migration_db: MigrationDatabase,
):
    from app.analytics.comparable_measurements import ComparableRawMetric
    from app.analytics.metric_horizons import MetricHorizon
    from app.infrastructure.persistence.comparable_performance import (
        BuildComparablePerformanceEvidence,
    )
    from app.infrastructure.persistence.decision_context import (
        SqlAlchemyDecisionContextReadRepository,
    )
    from app.infrastructure.persistence.decision_refresh import selected_input_fingerprint

    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    await metric(db, item_id)
    provider = DeterministicProvider(db)
    local = refresh_dispatcher(db, provider)
    assert await local.dispatch_once()
    initial = selected_input_fingerprint(provider.contexts[-1], provider.producer)
    # A new artifact citing unavailable future metric sources is not selected by Stage 12.
    for identity in (item_id,):
        await metric(db, identity, name="likes", future=True)
    async with db.sessions() as session:
        baselines = tuple(
            (
                await session.scalars(
                    select(ContentItem.id).where(
                        ContentItem.social_account_id == account, ContentItem.id != item_id
                    )
                )
            ).all()
        )
    for identity in baselines:
        await metric(db, identity, name="likes")
    await BuildComparablePerformanceEvidence(db.sessions).execute(
        creator_id=actor.creator_id,
        content_item_id=item_id,
        metric=ComparableRawMetric.LIKES,
        horizon=MetricHorizon.HOURS_24,
    )
    assert await local.dispatch_once()
    current = await SqlAlchemyDecisionContextReadRepository(db.sessions).read_context(
        creator_id=actor.creator_id, social_account_id=account, decision_at=datetime.now(UTC)
    )
    assert selected_input_fingerprint(current, provider.producer) == initial
    assert provider.calls == 1 and len(await decisions(db)) == 1


async def test_time_only_availability_has_durable_wakeup_and_no_clock_churn(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    provider = DeterministicProvider(db)
    local = refresh_dispatcher(db, provider)
    assert await local.dispatch_once()
    snapshot = await metric(db, item_id, future=True, future_seconds=3)
    assert await local.dispatch_once()
    # Preparing identical selected inputs preserves the claim; the first delivery
    # durably schedules the exact known boundary without a redundant replay.
    assert not await local.dispatch_once()
    assert provider.calls == 1
    async with db.sessions() as session:
        intent = await session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
        )
        assert (
            intent
            and intent.dispatched_at is None
            and intent.last_error == "scheduled:availability"
        )
        wake = intent.available_at
        raw_before = tuple((await session.scalars(select(MetricSnapshot.id))).all())
    settled = await reader(db).execute(actor)
    assert settled.poll_after_seconds is None and not settled.results.decision_preparing
    # A restarted dispatcher resumes the persisted scheduled intent at its boundary.
    await asyncio.sleep(max(0, (wake - datetime.now(UTC)).total_seconds()) + 0.03)
    restarted = refresh_dispatcher(db, provider)
    assert await restarted.dispatch_once()
    assert provider.calls == 2 and len(await decisions(db)) == 2
    assert provider.contexts[-1].routing_status == RoutingStatus.WEAK_EVIDENCE_EXPERIMENT
    async with db.sessions() as session:
        assert tuple((await session.scalars(select(MetricSnapshot.id))).all()) == raw_before
        assert await session.get(MetricSnapshot, snapshot.id)
    for _ in range(3):
        async with db.sessions.begin() as session:
            await ensure_current_decision_refresh(session, item_id)
        assert await restarted.dispatch_once()
    assert provider.calls == 2


async def test_changed_provider_provenance_is_not_completed_replay(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    _, _, _, item_id = await assembled(db)
    first = DeterministicProvider(db)
    assert await refresh_dispatcher(db, first).dispatch_once()
    second = DeterministicProvider(db)
    second.producer = first.producer.model_copy(update={"model": "fixture-new-identity"})
    async with db.sessions.begin() as session:
        await ensure_current_decision_refresh(session, item_id)
    assert await refresh_dispatcher(db, second).dispatch_once()
    assert second.calls == 1 and len(await decisions(db)) == 2


@pytest.mark.parametrize(
    "metric_name",
    [
        "views",
        "reach",
        "likes",
        "comments",
        "shares",
        "saves",
        "watch_time_average_ms",
        "like_rate",
        "comment_rate",
        "share_rate",
        "save_rate",
        "views_per_reach",
    ],
)
async def test_each_manual_supported_metric_is_available_to_automatic_context(
    isolated_migration_db: MigrationDatabase,
    metric_name: str,
):
    from app.analytics.comparable_measurements import ComparableRawMetric, DerivedComparableMetric
    from app.infrastructure.persistence.decision_context import (
        SqlAlchemyDecisionContextReadRepository,
    )

    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    await metric(db, item_id)
    raw_sources = {
        "like_rate": ("likes", "reach"),
        "comment_rate": ("comments", "reach"),
        "share_rate": ("shares", "reach"),
        "save_rate": ("saves", "reach"),
        "views_per_reach": ("reach",),
    }.get(metric_name, () if metric_name == "views" else (metric_name,))
    async with db.sessions() as session:
        identities = tuple(
            (
                await session.scalars(
                    select(ContentItem.id).where(ContentItem.social_account_id == account)
                )
            ).all()
        )
    for identity in identities:
        for name in raw_sources:
            await metric(db, identity, 50, name=name)
    provider = DeterministicProvider(db)
    assert await refresh_dispatcher(db, provider).dispatch_once()
    ctx = provider.contexts[-1]
    assert any(row.metric.value == metric_name for row in ctx.performance_evidence)
    assert all(
        isinstance(row.metric, (ComparableRawMetric, DerivedComparableMetric))
        for row in ctx.performance_evidence
    )
    manual = await SqlAlchemyDecisionContextReadRepository(db.sessions).read_context(
        creator_id=actor.creator_id, social_account_id=account, decision_at=ctx.decision_at
    )
    assert manual.canonical_json() == ctx.canonical_json()
    assert provider.calls == 1


async def test_availability_schedule_survives_invalid_output_and_claim_replacement(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    await metric(db, item_id, future=True, future_seconds=3)
    provider = DeterministicProvider(db, invalid=True)
    local = refresh_dispatcher(db, provider)
    assert not await local.dispatch_once()
    # The builder's fact commit invalidated the claim; redelivery must preserve
    # the known next boundary even though the exact current output is parked.
    assert not await local.dispatch_once()
    async with db.sessions() as session:
        intent = await session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
        )
        assert (
            intent
            and intent.last_error == "scheduled:availability"
            and intent.dispatched_at is None
        )
        wake = intent.available_at
    assert provider.calls == 2
    assert (await reader(db).execute(actor)).poll_after_seconds is None
    await asyncio.sleep(max(0, (wake - datetime.now(UTC)).total_seconds()) + 0.03)
    provider.invalid = False
    assert await refresh_dispatcher(db, provider).dispatch_once()
    assert provider.calls == 3 and len(await decisions(db)) == 1


async def test_workspace_retry_backoff_and_read_only_projection(
    isolated_migration_db: MigrationDatabase,
):
    from app.content.models import ComparablePerformanceEvidence, ContentPerformanceAssociation

    db = isolated_migration_db
    actor, _, _, _ = await assembled(db)
    provider = DeterministicProvider(db)
    provider.transient = True
    assert not await refresh_dispatcher(db, provider).dispatch_once()
    async with db.sessions() as session:
        before = tuple(
            (
                await session.execute(
                    select(
                        OutboxEvent.id,
                        OutboxEvent.available_at,
                        OutboxEvent.dispatched_at,
                        OutboxEvent.claim_token,
                    )
                )
            ).all()
        )
        counts = [
            await session.scalar(select(func.count()).select_from(model))
            for model in (
                ComparablePerformanceEvidence,
                ContentPerformanceAssociation,
                DecisionRefresh,
                DecisionRow,
            )
        ]
    workspace = await reader(db).execute(actor)
    assert workspace.results.decision_preparing and workspace.poll_after_seconds == 10
    async with db.sessions() as session:
        assert (
            tuple(
                (
                    await session.execute(
                        select(
                            OutboxEvent.id,
                            OutboxEvent.available_at,
                            OutboxEvent.dispatched_at,
                            OutboxEvent.claim_token,
                        )
                    )
                ).all()
            )
            == before
        )
        assert [
            await session.scalar(select(func.count()).select_from(model))
            for model in (
                ComparablePerformanceEvidence,
                ContentPerformanceAssociation,
                DecisionRefresh,
                DecisionRow,
            )
        ] == counts


async def test_new_manual_evidence_during_inference_fails_current_publication(
    isolated_migration_db: MigrationDatabase,
):
    from app.analytics.comparable_measurements import ComparableRawMetric
    from app.analytics.metric_horizons import MetricHorizon
    from app.infrastructure.persistence.comparable_performance import (
        BuildComparablePerformanceEvidence,
    )

    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    await metric(db, item_id)
    provider = DeterministicProvider(db)
    provider.release = asyncio.Event()
    work = asyncio.create_task(
        DispatchDecisionRefresh(db.sessions, provider).start(
            DecisionRefreshInput(account_id=account)
        )
    )
    await asyncio.wait_for(provider.entered.wait(), 5)
    try:
        async with db.sessions() as session:
            identities = tuple(
                (
                    await session.scalars(
                        select(ContentItem.id).where(ContentItem.social_account_id == account)
                    )
                ).all()
            )
        for identity in identities:
            await metric(db, identity, name="likes")
        await BuildComparablePerformanceEvidence(db.sessions).execute(
            creator_id=actor.creator_id,
            content_item_id=item_id,
            metric=ComparableRawMetric.LIKES,
            horizon=MetricHorizon.HOURS_24,
        )
    finally:
        provider.release.set()
    with pytest.raises(StaleDecisionRefresh):
        await work
    assert await decisions(db) == []
    provider.release = None
    assert await refresh_dispatcher(db, provider).dispatch_once()
    assert len(await decisions(db)) == 1
    assert any(
        row.metric == ComparableRawMetric.LIKES
        for row in provider.contexts[-1].performance_evidence
    )


async def test_derived_coherent_observation_is_part_of_inflight_source_fence(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    _, account, _, item_id = await assembled(db)
    await metric(db, item_id, name="likes")
    await metric(db, item_id, name="reach", offset_minutes=1)
    async with db.sessions() as session:
        before, facts = await current_inputs(session, account)
    # Independent earliest raw IDs stay unchanged, while this later event can
    # make an existing supported coherent derived measurement available.
    await metric(db, item_id, 121, name="likes", offset_minutes=2)
    await metric(db, item_id, 121, name="reach", offset_minutes=2)
    async with db.sessions() as session:
        after, current = await current_inputs(session, account)
    assert facts[0]["metrics"] == current[0]["metrics"]
    assert before != after


async def test_shared_selection_query_plans(isolated_migration_db: MigrationDatabase):
    from app.content.models import ComparablePerformanceEvidence, ContentRepresentation
    from app.infrastructure.persistence.decision_context import performance_availability_reason
    from app.infrastructure.persistence.decision_refresh import NEXT_AVAILABILITY_SQL

    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    await metric(db, item_id)
    provider = DeterministicProvider(db)
    assert await refresh_dispatcher(db, provider).dispatch_once()
    async with db.sessions() as session:
        queries = [
            (CURRENT_INPUT_SQL, {"account": account}),
            (NEXT_AVAILABILITY_SQL, {"account": account, "cutoff": datetime.now(UTC)}),
            (
                "SELECT e.id FROM comparable_performance_evidence e "
                "JOIN content_items c ON c.id = e.target_content_item_id "
                "WHERE e.creator_id = :creator AND c.social_account_id = :account "
                "AND e.is_frozen ORDER BY e.target_published_at DESC",
                {"creator": actor.creator_id, "account": account},
            ),
            (
                "SELECT id FROM content_representations "
                "WHERE media_asset_id = :asset AND input_sha256 = :fingerprint",
                {
                    "asset": (await session.scalar(select(ContentRepresentation.media_asset_id))),
                    "fingerprint": (
                        await session.scalar(select(ContentRepresentation.input_sha256))
                    ),
                },
            ),
            (
                "SELECT representation_id, count(*) FROM content_semantic_annotations "
                "WHERE representation_id = :rep GROUP BY representation_id",
                {"rep": (await session.scalar(select(ContentRepresentation.id)))},
            ),
            (
                "SELECT representation_id, field, label, count(*) FROM semantic_human_labels "
                "WHERE representation_id = :rep GROUP BY representation_id, field, label",
                {"rep": (await session.scalar(select(ContentRepresentation.id)))},
            ),
        ]
        statement = select(
            ComparablePerformanceEvidence.id, performance_availability_reason(datetime.now(UTC))
        ).where(ComparablePerformanceEvidence.social_account_id == account)
        queries.append(
            (
                str(
                    statement.compile(db.engine.sync_engine, compile_kwargs={"literal_binds": True})
                ),
                {},
            )
        )
        for query, values in queries:
            plan = tuple((await session.scalars(text("EXPLAIN " + query), values)).all())
            assert plan


async def test_three_workspace_reads_never_construct_context_or_schedule(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
):
    from typing import Any

    from sqlalchemy import event

    from app.infrastructure.persistence.comparable_performance import (
        BuildComparablePerformanceEvidence,
    )
    from app.infrastructure.persistence.content_performance_associations import (
        BuildContentPerformanceAssociation,
    )
    from app.infrastructure.persistence.decision_context import (
        SqlAlchemyDecisionContextReadRepository,
    )

    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    await metric(db, item_id)
    provider = DeterministicProvider(db)
    assert await refresh_dispatcher(db, provider).dispatch_once()
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any):
        statements.append(statement)

    def forbidden(*_args: Any, **_kwargs: Any):
        pytest.fail("workspace GET reached construction/provider/scheduling")

    with monkeypatch.context() as guard:
        guard.setattr(SqlAlchemyDecisionContextReadRepository, "read_context", forbidden)
        guard.setattr(SqlAlchemyDecisionContextReadRepository, "select_inputs", forbidden)
        guard.setattr(DecisionContextV1, "__init__", forbidden)
        guard.setattr(BuildComparablePerformanceEvidence, "execute", forbidden)
        guard.setattr(BuildContentPerformanceAssociation, "execute", forbidden)
        guard.setattr(provider, "generate", forbidden)
        guard.setattr(
            "app.infrastructure.persistence.decision_refresh.ensure_account_decision_refresh",
            forbidden,
        )
        event.listen(db.engine.sync_engine, "before_cursor_execute", record)
        try:
            for _ in range(3):
                start = len(statements)
                assert (await reader(db).execute(actor)).results.decision
                assert len(statements) - start <= 13
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert all(sql.lstrip().startswith(("SELECT", "WITH")) for sql in statements)
    assert provider.calls == 1
    async with db.sessions() as session:
        ids = tuple((await session.scalars(select(ContentItem.id))).all())
    for identity in ids:
        await metric(db, identity, name="likes")
    # The selected Stage 10 input identity is persisted before the next refresh.
    with monkeypatch.context() as guard:
        guard.setattr(SqlAlchemyDecisionContextReadRepository, "read_context", forbidden)
        guard.setattr(DecisionContextV1, "__init__", forbidden)
        for _ in range(3):
            assert (await reader(db).execute(actor)).results.decision is None
    assert provider.calls == 1


async def test_irrelevant_future_observations_preserve_schedule_and_ack_token(
    isolated_migration_db: MigrationDatabase,
):
    from typing import Any

    from sqlalchemy import event

    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    await metric(db, item_id)
    async with db.sessions() as session:
        baselines = tuple(
            (
                await session.scalars(
                    select(ContentItem.id).where(
                        ContentItem.social_account_id == account, ContentItem.id != item_id
                    )
                )
            ).all()
        )
    for identity in baselines:
        await metric(db, identity, 55, name="likes")
    provider = DeterministicProvider(db)
    local = refresh_dispatcher(db, provider)
    assert await local.dispatch_once()
    while await local.dispatch_once():
        pass

    async def state():
        async with db.sessions() as session:
            row = await session.scalar(
                select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
            )
            assert row
            return (
                row.available_at,
                row.dispatched_at,
                row.claim_token,
                row.claimed_until,
                row.payload,
            )

    before = await state()
    updates: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any):
        if "outbox_events" in statement and statement.lstrip().startswith(("UPDATE", "INSERT")):
            updates.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        for offset, seconds in ((10, 30), (20, 20), (30, 10)):
            await metric(
                db,
                item_id,
                120 + offset,
                future=True,
                future_seconds=seconds,
                offset_minutes=offset,
            )
            assert await state() == before
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert not updates
    assert not await local.dispatch_once()
    assert (await reader(db).execute(actor)).results.decision
    # A relevant future likes source retains its wake when earlier dominated views arrive.
    await metric(db, item_id, name="likes", future=True, future_seconds=60)
    assert await local.dispatch_once()
    while await local.dispatch_once():
        pass
    scheduled = await state()
    assert scheduled[1] is None and scheduled[0] > datetime.now(UTC)
    await metric(db, item_id, 160, future=True, future_seconds=5, offset_minutes=40)
    assert await state() == scheduled
    # Claim current work, then irrelevant insertion must not invalidate its CAS.
    async with db.sessions.begin() as session:
        await ensure_current_decision_refresh(session, item_id)
    claimed = await local._claim_next()  # pyright: ignore[reportPrivateUsage]
    assert claimed
    await metric(db, item_id, 170, future=True, future_seconds=3, offset_minutes=50)
    await local._mark_dispatched(claimed, scheduled[0])  # pyright: ignore[reportPrivateUsage]
    after = await state()
    assert after[0] == scheduled[0] and after[2] is None


async def test_relevant_boundary_replacement_ack_race_and_rollback(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    _, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    await metric(db, item_id, offset_minutes=30)
    async with db.sessions() as session:
        baselines = tuple(
            (
                await session.scalars(
                    select(ContentItem.id).where(
                        ContentItem.social_account_id == account, ContentItem.id != item_id
                    )
                )
            ).all()
        )
    for identity in baselines:
        await metric(db, identity, 55, name="likes")
    provider = DeterministicProvider(db)
    local = refresh_dispatcher(db, provider)
    assert await local.dispatch_once()
    while await local.dispatch_once():
        pass

    async def wake():
        async with db.sessions() as session:
            row = await session.scalar(
                select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
            )
            assert row
            return row.available_at, row.dispatched_at, row.claim_token, row.payload

    async with db.sessions.begin() as session:
        await ensure_current_decision_refresh(session, item_id)
    old = await local._claim_next()  # pyright: ignore[reportPrivateUsage]
    assert old
    t3 = await metric(db, item_id, 125, future=True, future_seconds=120, offset_minutes=10)
    # Relevant new work invalidates the older acknowledgement even before dispatch.
    await local._mark_dispatched(old)  # pyright: ignore[reportPrivateUsage]
    assert (await wake())[1] is None
    assert await local.dispatch_once()
    while await local.dispatch_once():
        pass
    async with db.sessions() as session:
        raw = await session.get(MetricSnapshot, t3.id)
        assert raw and (await wake())[0] == raw.fetched_at
    t2 = await metric(db, item_id, 60, name="likes", future=True, future_seconds=60)
    assert await local.dispatch_once()
    while await local.dispatch_once():
        pass
    async with db.sessions() as session:
        raw = await session.get(MetricSnapshot, t2.id)
        assert raw and (await wake())[0] == raw.fetched_at
    stable = await wake()
    await metric(db, item_id, 130, future=True, future_seconds=20, offset_minutes=20)
    assert await wake() == stable
    # A rolled-back earlier relevant availability must not leave a durable wake.
    async with db.sessions() as session:
        item = await session.get(ContentItem, item_id)
        assert item and item.published_at
        existing = await session.get(MetricSnapshot, t3.id)
        assert existing
        payload_id = existing.provider_payload_id
        fetched = datetime.now(UTC) + timedelta(seconds=10)
        session.add(
            MetricSnapshot(
                content_item_id=item_id,
                provider_payload_id=payload_id,
                metric_name="views",
                metric_value=Decimal(135),
                observed_at=item.published_at + timedelta(hours=24),
                fetched_at=fetched,
            )
        )
        await session.flush()
        await ensure_current_decision_refresh(session, item_id, only_if_changed=True)
        await session.rollback()
    assert await wake() == stable
    assert provider.calls == 1


async def test_future_metric_without_comparable_population_has_no_wakeup(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    _, _, _, item_id = await assembled(db)
    provider = DeterministicProvider(db)
    local = refresh_dispatcher(db, provider)
    assert await local.dispatch_once()
    await metric(db, item_id, future=True, future_seconds=60)
    assert not await local.dispatch_once()
    async with db.sessions() as session:
        intent = await session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
        )
        assert intent and intent.dispatched_at is not None
        plan = intent.payload["currentness"]
        assert isinstance(plan, dict) and plan["next_available_at"] is None
    assert provider.calls == 1


@pytest.mark.parametrize(
    "metric_name",
    [
        "views",
        "reach",
        "likes",
        "comments",
        "shares",
        "saves",
        "watch_time_average_ms",
        "like_rate",
        "comment_rate",
        "share_rate",
        "save_rate",
        "views_per_reach",
    ],
)
async def test_dominated_future_sources_for_every_supported_metric_do_not_wake(
    isolated_migration_db: MigrationDatabase,
    metric_name: str,
):
    db = isolated_migration_db
    _, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    await metric(db, item_id)
    names = {
        "like_rate": ("likes", "reach"),
        "comment_rate": ("comments", "reach"),
        "share_rate": ("shares", "reach"),
        "save_rate": ("saves", "reach"),
        "views_per_reach": ("views", "reach"),
    }.get(metric_name, (metric_name,))
    async with db.sessions() as session:
        identities = tuple((await session.scalars(select(ContentItem.id))).all())
    for identity in identities:
        for name in names:
            if name != "views":
                await metric(db, identity, 50, name=name)
    provider = DeterministicProvider(db)
    local = refresh_dispatcher(db, provider)
    assert await local.dispatch_once()
    while await local.dispatch_once():
        pass
    assert any(
        row.metric.value == metric_name for row in provider.contexts[-1].performance_evidence
    )

    async def state():
        async with db.sessions() as session:
            row = await session.scalar(
                select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
            )
            assert row
            return row.available_at, row.dispatched_at, row.claim_token, row.payload

    before = await state()
    for index, name in enumerate(names):
        await metric(
            db,
            item_id,
            180 + index,
            name=name,
            future=True,
            future_seconds=60 - index * 10,
            offset_minutes=10,
        )
        assert await state() == before
    assert not await local.dispatch_once()
    assert provider.calls == 1 and len(await decisions(db)) == 1


async def test_source_change_before_any_refresh_handoff_is_fenced_without_context(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
):
    from app.infrastructure.persistence.decision_context import (
        SqlAlchemyDecisionContextReadRepository,
    )

    db = isolated_migration_db
    actor, _, asset_id, _ = await assembled(db)
    provider = DeterministicProvider(db)
    assert await refresh_dispatcher(db, provider).dispatch_once()
    assert (await reader(db).execute(actor)).results.decision
    async with db.sessions.begin() as session:
        await session.execute(
            update(ContentMediaAsset)
            .where(ContentMediaAsset.id == asset_id)
            .values(source_revision=2, sha256="b" * 64)
        )

    def forbidden(*_args: object, **_kwargs: object):
        pytest.fail("source currentness check constructed a context")

    monkeypatch.setattr(SqlAlchemyDecisionContextReadRepository, "read_context", forbidden)
    for _ in range(3):
        assert (await reader(db).execute(actor)).results.decision is None


async def test_evidence_limit_omitted_future_candidate_preserves_current_decision(
    isolated_migration_db: MigrationDatabase,
):
    from app.analytics.comparable_measurements import ComparableRawMetric
    from app.infrastructure.persistence.decision_context import (
        SqlAlchemyDecisionContextReadRepository,
    )
    from app.infrastructure.persistence.decision_refresh import selected_input_data

    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    async with db.sessions() as session:
        identities = tuple((await session.scalars(select(ContentItem.id))).all())
    for identity in identities:
        for name in ComparableRawMetric:
            if name == ComparableRawMetric.VIEWS and identity != item_id:
                continue
            if identity != item_id or name != ComparableRawMetric.WATCH_TIME_AVERAGE_MS:
                await metric(db, identity, 50, name=name.value)
    provider = DeterministicProvider(db)
    local = refresh_dispatcher(db, provider)
    while await local.dispatch_once():
        pass
    assert len(provider.contexts[-1].performance_evidence) == 10

    async def state():
        async with db.sessions() as session:
            row = await session.scalar(
                select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
            )
            assert row
            return row.available_at, row.dispatched_at, row.claim_token, row.payload

    before = await state()
    initial = selected_input_data(provider.contexts[-1])
    await metric(db, item_id, 50, name="watch_time_average_ms", future=True, future_seconds=60)
    projected = await SqlAlchemyDecisionContextReadRepository(db.sessions).read_context(
        creator_id=actor.creator_id,
        social_account_id=account,
        decision_at=datetime.now(UTC) + timedelta(seconds=61),
    )
    assert selected_input_data(projected) == initial
    assert await state() == before
    assert (await reader(db).execute(actor)).results.decision
    assert not await local.dispatch_once()
    assert provider.calls == 1


@pytest.mark.parametrize("rank,name", [(9, "shares"), (10, "views"), (11, "views_per_reach")])
async def test_future_candidate_at_canonical_rank_boundary(
    isolated_migration_db: MigrationDatabase,
    rank: int,
    name: str,
):
    from app.analytics.comparable_measurements import ComparableRawMetric
    from app.infrastructure.persistence.decision_context import (
        SqlAlchemyDecisionContextReadRepository,
    )
    from app.infrastructure.persistence.decision_refresh import currentness_identity

    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    async with db.sessions() as session:
        identities = tuple((await session.scalars(select(ContentItem.id))).all())
    for identity in identities:
        for raw in ComparableRawMetric:
            if raw == ComparableRawMetric.VIEWS and identity != item_id:
                continue
            if identity == item_id and raw.value == name:
                continue
            await metric(
                db,
                identity,
                50,
                name=raw.value,
                offset_minutes=1
                if identity == item_id and rank == 11 and raw == ComparableRawMetric.VIEWS
                else 0,
            )
    provider = DeterministicProvider(db)
    local = refresh_dispatcher(db, provider)
    while await local.dispatch_once():
        pass
    old = provider.contexts[-1]
    assert len(old.performance_evidence) == 10
    async with db.sessions() as session:
        before_identity = await currentness_identity(session, account, datetime.now(UTC))
        row = await session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
        )
        assert row
        before = row.available_at, row.dispatched_at, row.claim_token, row.payload
    if rank == 11:
        await metric(db, item_id, 60, name="views", future=True, future_seconds=3, offset_minutes=2)
        await metric(db, item_id, 60, name="reach", future=True, future_seconds=3, offset_minutes=2)
    else:
        await metric(db, item_id, 60, name=name, future=True, future_seconds=3)
    async with db.sessions() as session:
        row = await session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
        )
        assert row
        after = row.available_at, row.dispatched_at, row.claim_token, row.payload
        projected_identity = await currentness_identity(
            session, account, datetime.now(UTC) + timedelta(seconds=4)
        )
    assert (projected_identity != before_identity) == (rank <= 10)
    if rank == 11:
        assert after == before
        assert not await local.dispatch_once()
        assert (await reader(db).execute(actor)).results.decision
        return
    assert after != before
    while await local.dispatch_once():
        pass
    assert provider.calls == 1
    await asyncio.sleep(3.1)
    # A new dispatcher recovers the persisted availability wake without reinsertion.
    restarted = refresh_dispatcher(db, provider)
    while await restarted.dispatch_once():
        pass
    assert provider.calls == 2
    new = provider.contexts[-1]
    assert len(new.performance_evidence) == 10
    assert new.performance_evidence[rank - 1].metric.value == name
    assert {row.ref.id for row in old.performance_evidence} != {
        row.ref.id for row in new.performance_evidence
    }
    manual = await SqlAlchemyDecisionContextReadRepository(db.sessions).read_context(
        creator_id=actor.creator_id, social_account_id=account, decision_at=new.decision_at
    )
    assert manual.canonical_json() == new.canonical_json()
    await asyncio.sleep(0.1)
    assert not await restarted.dispatch_once()
    assert provider.calls == 2 and len(await decisions(db)) == 2


async def test_limit_omitted_candidates_preserve_relevant_wake_writes_and_claim(
    isolated_migration_db: MigrationDatabase,
):
    from typing import Any

    from sqlalchemy import event

    from app.analytics.comparable_measurements import ComparableRawMetric

    db = isolated_migration_db
    actor, account, _, item_id = await assembled(db)
    await history(db, account, item_id)
    async with db.sessions() as session:
        identities = tuple((await session.scalars(select(ContentItem.id))).all())
    for identity in identities:
        for name in ComparableRawMetric:
            if name == ComparableRawMetric.VIEWS and identity != item_id:
                continue
            if identity == item_id and name == ComparableRawMetric.WATCH_TIME_AVERAGE_MS:
                continue
            await metric(
                db,
                identity,
                50,
                name=name.value,
                offset_minutes=30
                if identity == item_id and name == ComparableRawMetric.VIEWS
                else 0,
            )
    provider = DeterministicProvider(db)
    local = refresh_dispatcher(db, provider)
    while await local.dispatch_once():
        pass
    assert len(provider.contexts[-1].performance_evidence) == 10
    await metric(db, item_id, 60, future=True, future_seconds=120, offset_minutes=10)
    while await local.dispatch_once():
        pass

    async def state():
        async with db.sessions() as session:
            row = await session.scalar(
                select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
            )
            assert row
            return (
                row.available_at,
                row.dispatched_at,
                row.claim_token,
                row.claimed_until,
                row.payload,
            )

    scheduled = await state()
    assert scheduled[0] > datetime.now(UTC) and scheduled[1] is None
    # Claim old work before an omitted fact arrives; its acknowledgement remains valid.
    async with db.sessions.begin() as session:
        await ensure_current_decision_refresh(session, item_id)
    claimed = await local._claim_next()  # pyright: ignore[reportPrivateUsage]
    assert claimed
    before = await state()
    writes: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any):
        if "outbox_events" in statement and statement.lstrip().startswith(("INSERT", "UPDATE")):
            writes.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        for index in range(8):
            await metric(
                db,
                item_id,
                70 + index,
                name="watch_time_average_ms",
                future=True,
                future_seconds=15 + index,
                offset_minutes=index,
            )
            assert await state() == before
            assert (await reader(db).execute(actor)).results.decision
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert writes == []
    await local._mark_dispatched(claimed, scheduled[0])  # pyright: ignore[reportPrivateUsage]
    assert (await state())[0] == scheduled[0]
    # A relevant earlier replacement invalidates an old claim and moves T3 to T2.
    async with db.sessions.begin() as session:
        await ensure_current_decision_refresh(session, item_id)
    old = await local._claim_next()  # pyright: ignore[reportPrivateUsage]
    assert old
    await metric(db, item_id, 80, future=True, future_seconds=60)
    await local._mark_dispatched(old)  # pyright: ignore[reportPrivateUsage]
    assert (await state())[1] is None
    while await local.dispatch_once():
        pass
    assert (await state())[0] < scheduled[0]
    assert provider.calls == 1


@pytest.mark.parametrize(
    "metric_name",
    [
        "views",
        "reach",
        "likes",
        "comments",
        "shares",
        "saves",
        "watch_time_average_ms",
        "like_rate",
        "comment_rate",
        "share_rate",
        "save_rate",
        "views_per_reach",
    ],
)
async def test_every_metric_kind_below_selected_limit_is_irrelevant(
    isolated_migration_db: MigrationDatabase,
    metric_name: str,
):
    from app.analytics.comparable_measurements import ComparableRawMetric, DerivedComparableMetric
    from app.analytics.metric_horizons import MetricHorizon
    from app.content.models import ComparablePerformanceEvidence
    from app.infrastructure.persistence.comparable_performance import (
        BuildComparablePerformanceEvidence,
    )
    from app.infrastructure.persistence.decision_context import (
        SqlAlchemyDecisionContextReadRepository,
    )
    from app.infrastructure.persistence.decision_refresh import selected_input_data

    db = isolated_migration_db
    actor, account, _, target_id = await assembled(db)
    async with db.sessions.begin() as session:
        original = await session.get(ContentItem, target_id)
        assert original and original.published_at
        await session.execute(
            update(ContentItem)
            .where(
                ContentItem.social_account_id == account,
                ContentItem.id != target_id,
            )
            .values(published_at=original.published_at - timedelta(days=30))
        )
    await history(db, account, target_id)
    sources = {
        "like_rate": ("likes", "reach"),
        "comment_rate": ("comments", "reach"),
        "share_rate": ("shares", "reach"),
        "save_rate": ("saves", "reach"),
        "views_per_reach": ("views", "reach"),
    }.get(metric_name, (metric_name,))
    primary = "views" if metric_name == "watch_time_average_ms" else "watch_time_average_ms"
    secondary = next(
        raw.value for raw in ComparableRawMetric if raw.value not in {*sources, primary}
    )
    async with db.sessions() as session:
        target = await session.get(ContentItem, target_id)
        assert target and target.published_at
        publication = target.published_at
        baselines = tuple(
            (
                await session.scalars(
                    select(ContentItem.id).where(
                        ContentItem.social_account_id == account,
                        ContentItem.published_at < publication,
                    )
                )
            ).all()
        )
    for identity in baselines:
        for name in {primary, secondary, *sources}:
            if name != "views":  # history already has this exact observation
                await metric(db, identity, 50, name=name)
    newer: list[UUID] = []
    for index in range(9):
        async with db.sessions.begin() as session:
            item = ContentItem(
                social_account_id=account,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(uuid4()),
                kind="short_video",
                raw_payload={},
                published_at=publication + timedelta(minutes=index + 1),
                fetched_at=datetime.now(UTC),
            )
            session.add(item)
            await session.flush()
            identity = item.id
        newer.append(identity)
        await metric(db, identity, 50, name=primary)
        evidence = await BuildComparablePerformanceEvidence(db.sessions).execute(
            creator_id=actor.creator_id,
            content_item_id=identity,
            metric=ComparableRawMetric(primary),
            horizon=MetricHorizon.HOURS_24,
        )
        assert isinstance(evidence, ComparablePerformanceEvidence)
    await metric(db, newer[-1], 50, name=secondary)
    evidence = await BuildComparablePerformanceEvidence(db.sessions).execute(
        creator_id=actor.creator_id,
        content_item_id=newer[-1],
        metric=ComparableRawMetric(secondary),
        horizon=MetricHorizon.HOURS_24,
    )
    assert isinstance(evidence, ComparablePerformanceEvidence)
    provider = DeterministicProvider(db)
    local = refresh_dispatcher(db, provider)
    while await local.dispatch_once():
        pass
    initial = provider.contexts[-1]
    assert len(initial.performance_evidence) == 10
    assert initial.recent_content[-1].ref.id == target_id

    async def state():
        async with db.sessions() as session:
            row = await session.scalar(
                select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
            )
            assert row
            return row.available_at, row.dispatched_at, row.claim_token, row.payload

    before = await state()
    for name in sources:
        await metric(db, target_id, 60, name=name, future=True, future_seconds=60)
        assert await state() == before
    typed_metric = (
        ComparableRawMetric(metric_name)
        if metric_name in set(ComparableRawMetric)
        else DerivedComparableMetric(metric_name)
    )
    candidate = await BuildComparablePerformanceEvidence(db.sessions).execute(
        creator_id=actor.creator_id,
        content_item_id=target_id,
        metric=typed_metric,
        horizon=MetricHorizon.HOURS_24,
    )
    assert isinstance(candidate, ComparablePerformanceEvidence)
    assert await state() == before
    # Frozen artifact persistence also applies the same selection-limit relevance.
    async with db.sessions() as session:
        projected = await SqlAlchemyDecisionContextReadRepository(session=session).read_context(
            creator_id=actor.creator_id,
            social_account_id=account,
            decision_at=datetime.now(UTC) + timedelta(seconds=61),
        )
    assert selected_input_data(projected) == selected_input_data(initial)
    assert candidate.id not in {row.ref.id for row in projected.performance_evidence}
    assert (await reader(db).execute(actor)).results.decision
    while await local.dispatch_once():
        pass
    assert provider.calls == 1
    async with db.sessions() as session:
        intent = await session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_type == DECISION_REFRESH_REQUESTED)
        )
        assert intent
        plan = intent.payload["currentness"]
        assert isinstance(plan, dict) and plan["next_available_at"] is None
