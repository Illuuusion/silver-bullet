"""Disposable PostgreSQL only; preserve old draft identity, evidence and publication boundaries."""

from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import text

from app.decision.decision import DecisionStatus
from app.infrastructure.persistence.creator_decision_views import (
    CreatorDecisionConflict,
    CreatorDecisionNotFound,
)
from app.infrastructure.persistence.creator_drafts import CreatorDrafts, SaveDraft
from app.planning.reel_briefs import PrepareBrief
from test_decision_outcome_integration import (
    _seed as seed_decision,  # pyright: ignore[reportPrivateUsage]
)
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_reel_briefs import context


@pytest.mark.integration
@pytest.mark.asyncio
async def test_existing_draft_preview_save_history_and_boundaries(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    service = CreatorDrafts(db.sessions)
    original = await service.use(creator, account, decision)
    # The exact old pilot shape, entirely synthetic.
    old = await service.save(
        creator,
        account,
        original.id,
        SaveDraft(
            version=1,
            concept="Explain a common process",
            objective="Explain a common process",
            hook="",
            intended_content_format="Short video",
        ),
    )
    old = await service.save(
        creator,
        account,
        old.id,
        SaveDraft(
            version=2,
            concept=old.concept,
            objective=old.objective,
            hook=old.hook,
            intended_content_format=old.intended_content_format,
        ),
    )
    assert old.version == 3 and old.creator_context is None and old.production_plan is None
    async with db.sessions() as session:
        evidence_before = await session.scalar(
            text(
                "SELECT md5(context_json::text || output_json::text) "
                "FROM decisions WHERE decision_id=:id"
            ),
            {"id": decision},
        )
    request = PrepareBrief(version=3, language="en", creator_context=context())
    preview = await service.prepare(creator, account, old.id, request)
    assert preview.readiness.state == "INCOMPLETE"
    assert await service.prepare(creator, account, old.id, request) == preview
    assert await service.get(creator, account, old.id) == old  # Preview never overwrites.
    with pytest.raises(CreatorDecisionNotFound):
        await service.prepare(uuid4(), account, old.id, request)
    with pytest.raises(CreatorDecisionNotFound):
        await service.prepare(creator, uuid4(), old.id, request)
    plan = preview.production_plan.model_copy(update={"creator_reviewed": True})
    fields = preview.model_dump(exclude={"readiness"})
    fields["production_plan"] = plan.model_dump()
    saved = await service.save(
        creator, account, old.id, SaveDraft.model_validate({**fields, "version": 3})
    )
    assert saved.id == old.id and saved.version == 4 and saved.readiness.state == "READY_TO_FILM"
    assert await service.get(creator, account, saved.id) == saved
    assert (await service.use(creator, account, decision)).id == old.id
    with pytest.raises(CreatorDecisionConflict):
        await service.prepare(creator, account, old.id, request)
    with pytest.raises(CreatorDecisionConflict):
        await service.save(
            creator, account, old.id, SaveDraft.model_validate({**fields, "version": 3})
        )
    # Legacy save retains the plan and context but clears its old review after an edit.
    manual = await service.save(
        creator,
        account,
        saved.id,
        SaveDraft(
            version=4,
            concept=saved.concept,
            objective=saved.objective,
            hook="My manually edited opening",
            intended_content_format=saved.intended_content_format,
        ),
    )
    assert manual.creator_context == saved.creator_context
    assert manual.production_plan and not manual.production_plan.creator_reviewed
    request.version = 5
    await service.prepare(creator, account, old.id, request)
    assert (await service.get(creator, account, old.id)).hook == manual.hook
    async with db.sessions.begin() as session:
        await session.execute(
            text("""INSERT INTO decisions (decision_id, creator_id, social_account_id,
          context_fingerprint, decision_schema_version, status, context_json, model_context_json,
          output_json, producer_json, generated_at, attempt_count)
          SELECT :new, creator_id, social_account_id, context_fingerprint, decision_schema_version,
          status, context_json, model_context_json, output_json, producer_json, generated_at,
          attempt_count FROM decisions WHERE decision_id=:old"""),
            {"new": uuid4(), "old": decision},
        )
    assert await service.prepare(creator, account, old.id, request) == preview
    async with db.sessions() as session:
        assert (
            await session.scalar(
                text(
                    "SELECT md5(context_json::text || output_json::text) "
                    "FROM decisions WHERE decision_id=:id"
                ),
                {"id": decision},
            )
            == evidence_before
        )
        assert (
            await session.scalar(
                text("SELECT source_decision_id FROM content_briefs WHERE id=:id"), {"id": old.id}
            )
            == decision
        )
        for table in (
            "decision_dispositions",
            "decision_executions",
            "decision_trial_publications",
            "outbox_events",
        ):
            assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 0
        assert await session.scalar(text("SELECT count(*) FROM content_briefs")) == 1
    # Retention-aware rollback: no silent loss of creator input.
    with migration_url(db.url), pytest.raises(Exception, match="must be retained"):
        command.downgrade(alembic_config(), "0053_draft_publication")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_migration_has_no_backfill_and_empty_rollback(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    brief_id = uuid4()
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0053_draft_publication")
    async with db.sessions.begin() as session:
        await session.execute(
            text("""INSERT INTO content_briefs
            (id, creator_id, source_decision_id, version, status, concept, objective,
             hook, intended_content_format)
            VALUES (:id, :creator, :decision, 3, 'draft', 'Explain a common process',
                    'Explain a common process', '', 'Short video')"""),
            {"id": brief_id, "creator": creator, "decision": decision},
        )
    with migration_url(db.url):
        command.upgrade(alembic_config(), "head")
    restored = await CreatorDrafts(db.sessions).get(creator, account, brief_id)
    assert restored.id == brief_id and restored.version == 3
    assert restored.concept == restored.objective == "Explain a common process"
    assert restored.hook == "" and restored.production_plan is None
    assert restored.creator_context is None and restored.readiness.state == "INCOMPLETE"
    from historical_migration_copy import historical_copy

    async with historical_copy(db, "0054_reel_brief_context") as historical:
        with migration_url(historical.url):
            command.downgrade(alembic_config(), "0053_draft_publication")
            command.upgrade(alembic_config(), "head")
        assert await CreatorDrafts(historical.sessions).get(creator, account, brief_id) == restored


@pytest.mark.integration
@pytest.mark.asyncio
async def test_context_only_save_never_recomposes_manual_text(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    service = CreatorDrafts(db.sessions)
    original = await service.use(creator, account, decision)
    saved = await service.save(
        creator,
        account,
        original.id,
        SaveDraft(
            version=1,
            concept="My own working title",
            objective="My authored core message",
            hook="My authored opening line",
            intended_content_format="Talking to camera",
            creator_context=context(),
        ),
    )
    assert saved.production_plan is None and saved.readiness.state == "INCOMPLETE"
    assert saved.creator_context == context()
    changed = context().model_copy(update={"topic": "Making a paper bookmark"})
    updated = await service.save(
        creator,
        account,
        saved.id,
        SaveDraft(
            version=2,
            concept=saved.concept,
            objective=saved.objective,
            hook=saved.hook,
            intended_content_format=saved.intended_content_format,
            creator_context=changed,
        ),
    )
    assert updated.id == original.id and updated.production_plan is None
    assert updated.hook == saved.hook and updated.objective == saved.objective
    assert updated.creator_context == changed
    assert await service.get(creator, account, updated.id) == updated
