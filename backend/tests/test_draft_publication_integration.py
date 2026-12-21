"""Real PostgreSQL generic association, import identity and durable handoff contracts."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.content.models import ContentItem, MetricSnapshot
from app.decision.decision import DecisionStatus
from app.infrastructure.persistence.creator_decision_views import (
    CreatorDecisionConflict,
    CreatorDecisionNotFound,
)
from app.infrastructure.persistence.creator_drafts import CreatorDrafts, SaveDraft
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.persistence.social_content import (
    SqlAlchemyContentItemRepository,
    SqlAlchemyProviderPayloadRepository,
)
from app.planning.draft_publication import LinkDraftPublication
from app.planning.models import ContentBrief
from app.social.application.dtos import NormalizedContentItem, ProviderPayloadInput
from app.workflows.metric_horizon_collection import (
    METRIC_HORIZON_COLLECTION_REQUESTED,
    MetricHorizonCollectionWorkflowInput,
)
from app.workflows.outbox import ContentPageSyncOutboxDispatcher
from test_decision_outcome_integration import (
    _seed as seed_decision,  # pyright: ignore[reportPrivateUsage]
)
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db


async def imported(db: MigrationDatabase, account: UUID, age: timedelta) -> UUID:
    now = datetime.now(UTC)
    external = str(uuid4())
    data = NormalizedContentItem(
        provider_content_id=external,
        kind="short_video",
        caption=None,
        permalink="https://www.instagram.com/reel/synthetic-test/",
        published_at=now - age,
        duration_seconds=None,
        raw_payload={},
        provider_api_version="test",
        fetched_at=now,
    )
    async with db.sessions.begin() as session:
        repository = SqlAlchemyContentItemRepository(session)
        record = await repository.create(account, "instagram", data)
        await SqlAlchemyProviderPayloadRepository(session).create(
            ProviderPayloadInput(
                provider="instagram",
                resource_type="content",
                external_id=external,
                payload={},
                payload_sha256=sha256(b"{}").hexdigest(),
                provider_api_version="test",
                fetched_at=now,
            ),
            account,
            record.id,
        )
        # Ordinary import replay maps to the same canonical ID, including after linkage.
        existing = await repository.find_by_provider_identity(account, external)
        assert existing and existing.id == record.id
        await repository.update(record.id, data)
    return record.id


async def request(
    drafts: CreatorDrafts,
    creator: UUID,
    account: UUID,
    brief: UUID,
    content: UUID,
    version: int = 1,
) -> LinkDraftPublication:
    candidates = await drafts.publications(creator, account, brief)
    candidate = next(item for item in candidates if item.content_item_id == content)
    return LinkDraftPublication(
        content_item_id=content,
        version=version,
        publication_identity=candidate.publication_identity,
        confirmed=True,
    )


async def metric_payload(db: MigrationDatabase, account: UUID, content: UUID) -> UUID:
    async with db.sessions.begin() as session:
        record = await SqlAlchemyProviderPayloadRepository(session).create(
            ProviderPayloadInput(
                provider="instagram",
                resource_type="metrics",
                external_id=str(content),
                payload={},
                payload_sha256=sha256(b"{}").hexdigest(),
                provider_api_version="test",
                fetched_at=datetime.now(UTC),
            ),
            account,
            content,
        )
        return record.id


@pytest.mark.integration
@pytest.mark.asyncio
async def test_owned_explicit_link_idempotency_and_provenance(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    other, other_account, _, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    drafts = CreatorDrafts(db.sessions)
    brief = await drafts.use(creator, account, decision)
    content = await imported(db, account, timedelta(hours=1))
    foreign = await imported(db, other_account, timedelta(hours=1))
    body = await request(drafts, creator, account, brief.id, content)
    for owner, social in ((other, account), (creator, other_account)):
        with pytest.raises(CreatorDecisionNotFound):
            await drafts.link(owner, social, brief.id, body)
    with pytest.raises(CreatorDecisionNotFound):
        await drafts.link(
            creator, account, brief.id, body.model_copy(update={"content_item_id": foreign})
        )
    for confirmation in (False, 1, "true", None):
        with pytest.raises(ValidationError):
            LinkDraftPublication.model_validate({**body.model_dump(), "confirmed": confirmation})
    with pytest.raises(CreatorDecisionConflict):
        await drafts.link(
            creator, account, brief.id, body.model_copy(update={"publication_identity": "a" * 64})
        )
    linked = await drafts.link(creator, account, brief.id, body)
    assert linked.publication and linked.publication.content_item_id == content
    assert linked.publication_confirmed_at and linked.version == 2
    assert [o.state for o in linked.observations] == ["pending"] * 3
    assert (await drafts.link(creator, account, brief.id, body)).version == 2
    assert await drafts.publications(creator, account, brief.id) == ()
    from app.planning.reel_briefs import CreatorContext, PrepareBrief

    with pytest.raises(CreatorDecisionConflict):
        await drafts.prepare(
            creator,
            account,
            brief.id,
            PrepareBrief(version=2, language="en", creator_context=CreatorContext()),
        )
    with pytest.raises(CreatorDecisionConflict):
        await drafts.save(
            creator,
            account,
            brief.id,
            SaveDraft(
                version=2,
                objective="x",
                concept="x",
                hook="",
                intended_content_format="short video",
            ),
        )
    async with db.sessions() as session:
        row = await session.get(ContentBrief, brief.id)
        assert row and row.source_decision_id == decision and row.status == "published"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.event_type == METRIC_HORIZON_COLLECTION_REQUESTED)
            )
            == 1
        )
        assert await session.scalar(text("SELECT count(*) FROM decision_executions")) == 0
        assert await session.scalar(select(func.count()).select_from(MetricSnapshot)) == 0
    async with db.sessions.begin() as session:
        for sql in (
            "UPDATE content_briefs SET concept = 'changed' WHERE id = :id",
            "UPDATE content_briefs SET creator_context = '{}'::jsonb WHERE id = :id",
            "UPDATE content_briefs SET production_plan = '{}'::jsonb WHERE id = :id",
            "UPDATE content_briefs SET published_content_item_id = NULL WHERE id = :id",
            "DELETE FROM content_briefs WHERE id = :id",
        ):
            with pytest.raises(DBAPIError, match="immutable"):
                async with session.begin_nested():
                    await session.execute(text(sql), {"id": brief.id})
        with pytest.raises(DBAPIError, match="identity is immutable"):
            async with session.begin_nested():
                await session.execute(
                    text("UPDATE content_items SET published_at = now() WHERE id = :id"),
                    {"id": content},
                )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_link_concurrency_duplicate_and_stale_save(isolated_migration_db: MigrationDatabase):
    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    drafts = CreatorDrafts(db.sessions)
    brief = await drafts.use(creator, account, decision)
    content = await imported(db, account, timedelta(days=9))
    body = await request(drafts, creator, account, brief.id, content)
    results = await asyncio.gather(
        *(drafts.link(creator, account, brief.id, body) for _ in range(3))
    )
    assert {r.version for r in results} == {2}
    assert [o.state for o in results[0].observations] == ["unavailable"] * 3
    # A new immutable Decision gives another draft in the SAME creator/account scope.
    newer = uuid4()
    async with db.sessions.begin() as session:
        await session.execute(
            text("""
        INSERT INTO decisions (decision_id, creator_id, social_account_id, context_fingerprint,
          decision_schema_version, status, context_json, model_context_json, output_json,
          producer_json, generated_at, attempt_count)
        SELECT :new, creator_id, social_account_id, context_fingerprint, decision_schema_version,
          status, context_json, model_context_json, output_json, producer_json, generated_at,
          attempt_count FROM decisions WHERE decision_id = :old
        """),
            {"new": newer, "old": decision},
        )
    second = await drafts.use(creator, account, newer)
    with pytest.raises(CreatorDecisionConflict):
        await drafts.link(creator, account, second.id, body)
    second_content = await imported(db, account, timedelta(hours=30))
    second_body = await request(drafts, creator, account, second.id, second_content)
    save = SaveDraft(
        version=1, objective="x", concept="x", hook="", intended_content_format="short video"
    )
    outcomes = await asyncio.gather(
        drafts.link(creator, account, second.id, second_body),
        drafts.save(creator, account, second.id, save),
        return_exceptions=True,
    )
    assert sum(isinstance(o, CreatorDecisionConflict) for o in outcomes) == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_transactional_outbox_rollback_redelivery_and_available_observation(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    drafts = CreatorDrafts(db.sessions)
    brief = await drafts.use(creator, account, decision)
    content = await imported(db, account, timedelta(hours=30))
    body = await request(drafts, creator, account, brief.id, content)
    # Force outbox failure inside the actual linking transaction.
    async with db.sessions.begin() as session:
        await session.execute(
            text("""CREATE FUNCTION reject_test_handoff() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'test handoff rejected'; END $$;""")
        )
        await session.execute(
            text("""CREATE TRIGGER reject_test_handoff BEFORE INSERT ON outbox_events
        FOR EACH ROW EXECUTE FUNCTION reject_test_handoff();""")
        )
    with pytest.raises(DBAPIError, match="test handoff rejected"):
        await drafts.link(creator, account, brief.id, body)
    assert (await drafts.get(creator, account, brief.id)).publication is None
    async with db.sessions.begin() as session:
        await session.execute(text("DROP TRIGGER reject_test_handoff ON outbox_events"))
    linked = await drafts.link(creator, account, brief.id, body)
    assert [o.state for o in linked.observations] == ["unavailable", "pending", "pending"]

    class Launcher:
        calls = 0

        async def start(self, data: object) -> str:
            self.calls += 1
            assert isinstance(data, MetricHorizonCollectionWorkflowInput)
            assert data.creator_id == creator
            assert data.content_item_id == content
            return "started"

    launcher = Launcher()
    dispatcher = ContentPageSyncOutboxDispatcher(
        launcher,
        metric_horizon_launcher=launcher,
        session_factory=db.sessions,
        aggregate_id=content,
    )
    assert await dispatcher.dispatch_once()
    assert not await dispatcher.dispatch_once()
    payload_id = await metric_payload(db, account, content)
    # Lost acknowledgement redelivers the same stable workflow input.
    async with db.sessions.begin() as session:
        event = await session.scalar(select(OutboxEvent).where(OutboxEvent.aggregate_id == content))
        assert event
        event.dispatched_at = None
        publication = await session.get(ContentItem, content)
        assert publication and publication.published_at
        session.add(
            MetricSnapshot(
                content_item_id=content,
                provider_payload_id=payload_id,
                metric_name="views",
                metric_value=Decimal(0),
                observed_at=publication.published_at + timedelta(hours=24),
                fetched_at=datetime.now(UTC),
            )
        )
    assert await dispatcher.dispatch_once()
    assert launcher.calls == 2
    assert (await drafts.get(creator, account, brief.id)).observations[0].state == "available"


async def same_account_decision(
    db: MigrationDatabase, creator: UUID, account: UUID, status: DecisionStatus
) -> UUID:
    from app.decision.context import RoutingStatus
    from app.decision.generate import output_bytes
    from app.decision.wire import model_context_json
    from app.infrastructure.persistence.decisions import DecisionRow
    from test_decision_v1 import context, output

    decision = uuid4()
    routing = (
        RoutingStatus.GENERIC_ONLY
        if status == DecisionStatus.GENERIC_IDEATION
        else RoutingStatus.WEAK_EVIDENCE_EXPERIMENT
    )
    ctx = context(routing, creator_id=creator, account_id=account)
    async with db.sessions.begin() as session:
        session.add(
            DecisionRow(
                decision_id=decision,
                creator_id=creator,
                social_account_id=account,
                context_fingerprint=ctx.context_fingerprint,
                decision_schema_version=1,
                status=status.value,
                context_json=ctx.canonical_json().decode(),
                model_context_json=model_context_json(ctx),
                output_json=output_bytes(output(ctx, status)).decode(),
                producer_json="{}",
                generated_at=datetime.now(UTC),
                attempt_count=1,
            )
        )
    return decision


@pytest.mark.integration
@pytest.mark.asyncio
async def test_competing_drafts_and_trial_links(isolated_migration_db: MigrationDatabase):
    from app.infrastructure.persistence.creator_decision_views import GetCreatorDecisionView
    from app.infrastructure.persistence.decision_outcomes import (
        DecisionOutcomeError,
        DecisionOutcomeService,
    )
    from test_decision_outcome_integration import (
        _direct_plan,  # pyright: ignore[reportPrivateUsage]
    )

    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    drafts = CreatorDrafts(db.sessions)
    first = await drafts.use(creator, account, decision)
    newer = await same_account_decision(db, creator, account, DecisionStatus.GENERIC_IDEATION)
    second = await drafts.use(creator, account, newer)
    content = await imported(db, account, timedelta(hours=1))
    body = await request(drafts, creator, account, first.id, content)
    results = await asyncio.gather(
        drafts.link(creator, account, first.id, body),
        drafts.link(creator, account, second.id, body),
        return_exceptions=True,
    )
    assert sum(isinstance(r, CreatorDecisionConflict) for r in results) == 1
    experiment = await same_account_decision(
        db, creator, account, DecisionStatus.WEAK_EVIDENCE_EXPERIMENT
    )
    execution, _ = await _direct_plan(db, creator, account, experiment)
    generic = await same_account_decision(db, creator, account, DecisionStatus.GENERIC_IDEATION)
    third = await drafts.use(creator, account, generic)
    # Publish after the separately predeclared experiment execution.
    racing_content = await imported(db, account, timedelta(0))
    racing_body = await request(drafts, creator, account, third.id, racing_content)
    outcomes = DecisionOutcomeService(db.sessions)
    results = await asyncio.gather(
        drafts.link(creator, account, third.id, racing_body),
        outcomes.link_published_trial(execution, 1, racing_content, creator, account),
        return_exceptions=True,
    )
    assert sum(isinstance(r, (CreatorDecisionConflict, DecisionOutcomeError)) for r in results) == 1
    # Explicitly exercise generic -> trial conflict and candidate exclusion.
    free = first if (await drafts.get(creator, account, first.id)).publication is None else second
    later = await imported(db, account, timedelta(0))
    await drafts.link(
        creator, account, free.id, await request(drafts, creator, account, free.id, later)
    )
    with pytest.raises(DecisionOutcomeError, match="generic draft"):
        await outcomes.link_published_trial(execution, 2, later, creator, account)
    candidates = await GetCreatorDecisionView(db.sessions).candidates(
        experiment, 2, creator, account, datetime.now(UTC)
    )
    assert later not in {c.content_item_id for c in candidates.items}
    # Explicitly exercise trial -> generic conflict and candidate exclusion.
    next_generic = await same_account_decision(
        db, creator, account, DecisionStatus.GENERIC_IDEATION
    )
    fourth = await drafts.use(creator, account, next_generic)
    trial_content = await imported(db, account, timedelta(0))
    trial_body = await request(drafts, creator, account, fourth.id, trial_content)
    await outcomes.link_published_trial(execution, 3, trial_content, creator, account)
    with pytest.raises(CreatorDecisionConflict, match="already linked"):
        await drafts.link(creator, account, fourth.id, trial_body)
    assert trial_content not in {
        c.content_item_id for c in await drafts.publications(creator, account, fourth.id)
    }


@pytest.mark.integration
@pytest.mark.asyncio
async def test_import_membership_stale_identity_and_availability_fences(
    isolated_migration_db: MigrationDatabase,
):
    from app.social.models import ProviderPayload

    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    drafts = CreatorDrafts(db.sessions)
    brief = await drafts.use(creator, account, decision)
    content = await imported(db, account, timedelta(hours=30))
    body = await request(drafts, creator, account, brief.id, content)
    async with db.sessions.begin() as session:
        payload = await session.scalar(
            select(ProviderPayload).where(ProviderPayload.content_item_id == content)
        )
        assert payload
        external = payload.external_id
        payload.external_id = "mismatched"
    assert await drafts.publications(creator, account, brief.id) == ()
    with pytest.raises(CreatorDecisionNotFound):
        await drafts.link(creator, account, brief.id, body)
    async with db.sessions.begin() as session:
        payload = await session.scalar(
            select(ProviderPayload).where(ProviderPayload.content_item_id == content)
        )
        assert payload
        payload.external_id = external
        item = await session.get(ContentItem, content)
        assert item and item.published_at
        item.published_at -= timedelta(seconds=1)
    with pytest.raises(CreatorDecisionConflict, match="changed"):
        await drafts.link(creator, account, brief.id, body)
    await drafts.link(
        creator, account, brief.id, await request(drafts, creator, account, brief.id, content)
    )
    payload_id = await metric_payload(db, account, content)
    async with db.sessions.begin() as session:
        item = await session.get(ContentItem, content)
        assert item and item.published_at
        # Real zero sample with a future fetch is not yet available.
        session.add(
            MetricSnapshot(
                content_item_id=content,
                provider_payload_id=payload_id,
                metric_name="views",
                metric_value=Decimal(0),
                observed_at=item.published_at + timedelta(hours=24),
                fetched_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
        await session.flush()
        repo = SqlAlchemyContentItemRepository(session)
        existing = await repo.find_by_provider_identity(account, item.external_content_id)
        assert existing and existing.id == content
        await repo.update(
            content,
            NormalizedContentItem(
                provider_content_id=item.external_content_id,
                kind="short_video",
                caption=None,
                permalink=item.permalink,
                published_at=item.published_at,
                duration_seconds=None,
                raw_payload={},
                provider_api_version="test",
                fetched_at=datetime.now(UTC),
            ),
        )
    assert (await drafts.get(creator, account, brief.id)).observations[0].state == "unavailable"
    async with db.sessions.begin() as session:
        item = await session.get(ContentItem, content)
        assert item and item.published_at
        await session.execute(
            text(
                "INSERT INTO metric_snapshots "
                "(id, content_item_id, provider_payload_id, metric_name, metric_value, "
                "observed_at, fetched_at, metric_available_at) VALUES "
                "(:snapshot, :id, :payload, 'views', 0, :observed, now(), NULL)"
            ),
            {
                "snapshot": uuid4(),
                "id": content,
                "payload": payload_id,
                "observed": item.published_at + timedelta(hours=24, seconds=1),
            },
        )
    assert (await drafts.get(creator, account, brief.id)).observations[0].state == "unavailable"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_publication_session_api_authentication_and_confirmation(
    isolated_migration_db: MigrationDatabase,
):
    from functools import partial

    from httpx import ASGITransport, AsyncClient

    from app.api.routes.workspace import get_drafts
    from app.config import Settings, get_settings
    from app.creators.models import Creator
    from app.identity.application import IdentityService
    from app.identity.models import User
    from app.identity.security import csrf_token
    from app.infrastructure.database import get_session
    from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository
    from app.main import app
    from test_decision_outcome_integration import (
        _api_session,  # pyright: ignore[reportPrivateUsage]
    )

    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    _, foreign_account, _, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    drafts = CreatorDrafts(db.sessions)
    brief = await drafts.use(creator, account, decision)
    content = await imported(db, account, timedelta(hours=1))
    body = (await request(drafts, creator, account, brief.id, content)).model_dump(mode="json")
    async with db.sessions.begin() as session:
        user = User()
        session.add(user)
        await session.flush()
        model = await session.get(Creator, creator)
        assert model
        model.owner_user_id = user.id
        issued = await IdentityService(SqlAlchemyIdentityRepository(session)).issue_session(user.id)
    settings = Settings(_env_file=None, web_origin="http://test", session_dev_cookie_enabled=True)  # pyright: ignore[reportCallIssue]
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session] = partial(_api_session, db)
    app.dependency_overrides[get_drafts] = lambda: drafts
    headers = {
        "X-Social-Account-Id": str(account),
        "Origin": "http://test",
        "X-CSRF-Token": csrf_token(issued.secret),
    }
    path = f"/api/v1/workspace/drafts/{brief.id}/link-publication"
    read = f"/api/v1/workspace/drafts/{brief.id}/publications"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.post(path, headers=headers, json=body)).status_code == 401
            client.cookies.set("superapp_session_dev", issued.secret)
            assert (
                await client.post(path, headers={**headers, "X-CSRF-Token": "a" * 64}, json=body)
            ).status_code == 403
            assert (
                await client.post(path, headers={**headers, "Origin": "http://foreign"}, json=body)
            ).status_code == 403
            assert (
                await client.post(
                    path,
                    headers={**headers, "X-Social-Account-Id": str(foreign_account)},
                    json=body,
                )
            ).status_code == 404
            assert (
                await client.post(path, headers=headers, json={**body, "confirmed": False})
            ).status_code == 422
            assert (
                await client.post(path, headers=headers, json={**body, "creator_id": str(creator)})
            ).status_code == 422
            response = await client.get(read, headers=headers)
            assert response.status_code == 200
            assert set(response.json()[0]) == {
                "caption",
                "content_item_id",
                "published_at",
                "permalink",
                "publication_identity",
            }
            assert (await client.get(path, headers=headers)).status_code == 405
            linked = await client.post(path, headers=headers, json=body)
            assert linked.status_code == 200
            async with db.sessions.begin() as session:
                item = await session.get(ContentItem, content)
                assert item
                await SqlAlchemyContentItemRepository(session).update(
                    content,
                    NormalizedContentItem(
                        provider_content_id=item.external_content_id,
                        kind="short_video",
                        caption=None,
                        permalink="https://www.instagram.com/reel/synthetic-updated/",
                        published_at=item.published_at,
                        duration_seconds=None,
                        raw_payload={},
                        provider_api_version="test",
                        fetched_at=datetime.now(UTC),
                    ),
                )
            retry = await client.post(path, headers=headers, json=body)
            assert retry.status_code == 200 and retry.json()["version"] == 2
            assert retry.json()["publication"]["permalink"].endswith("synthetic-updated/")
    finally:
        app.dependency_overrides.clear()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_migration_retention_database_scope_and_collector_owner(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
):
    from typing import cast

    from alembic import command

    from app.analytics.metric_horizons import MetricHorizon
    from app.workflows.content_metrics_sync_activities import ContentMetricsSyncActivities
    from app.workflows.metric_horizon_collection import CollectMetricHorizonActivityInput
    from app.workflows.metric_horizon_collection_activities import MetricHorizonCollectionActivities
    from test_media_analysis_artifacts_integration import alembic_config, migration_url

    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    other, other_account, _, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    drafts = CreatorDrafts(db.sessions)
    brief = await drafts.use(creator, account, decision)
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0052_decision_briefs")
        command.upgrade(alembic_config(), "head")
    assert (await drafts.get(creator, account, brief.id)) == brief
    content = await imported(db, account, timedelta(hours=1))
    foreign = await imported(db, other_account, timedelta(hours=1))
    future = await imported(db, account, timedelta(days=-1))
    assert future not in {
        p.content_item_id for p in await drafts.publications(creator, account, brief.id)
    }
    async with db.sessions.begin() as session:
        with pytest.raises(DBAPIError, match="scope mismatch"):
            async with session.begin_nested():
                await session.execute(
                    text("""UPDATE content_briefs SET status = 'published',
                    published_content_item_id = :content,
                    publication_confirmed_at = clock_timestamp()
                    WHERE id = :brief"""),
                    {"content": foreign, "brief": brief.id},
                )

    class NeverMetrics:
        async def sync_content_metrics(self, data: object):
            raise AssertionError("foreign creator must never reach provider")

    monkeypatch.setattr(
        "app.workflows.metric_horizon_collection_activities.SessionLocal", db.sessions
    )
    collector = MetricHorizonCollectionActivities(
        cast(ContentMetricsSyncActivities, NeverMetrics())
    )
    assert (
        await collector.get_metric_horizon_content(
            MetricHorizonCollectionWorkflowInput(creator_id=other, content_item_id=content)
        )
    ).published_at is None
    assert not (
        await collector.collect_metric_horizon(
            CollectMetricHorizonActivityInput(
                creator_id=other,
                content_item_id=content,
                horizon=MetricHorizon.HOURS_24,
                deadline=datetime.now(UTC) + timedelta(days=1),
            )
        )
    ).attempted
    await drafts.link(
        creator, account, brief.id, await request(drafts, creator, account, brief.id, content)
    )
    from historical_migration_copy import historical_copy

    async with historical_copy(db, "0053_draft_publication") as historical:
        with (
            migration_url(historical.url),
            pytest.raises(DBAPIError, match="confirmed draft links must be retained"),
        ):
            command.downgrade(alembic_config(), "0052_decision_briefs")
    assert (await drafts.get(creator, account, brief.id)).publication is not None
