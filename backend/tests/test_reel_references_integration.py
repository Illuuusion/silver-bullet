"""Synthetic PostgreSQL write acceptance; no live provider or preserved pilot writes."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from app.content.models import ContentItem
from app.decision.decision import DecisionStatus
from app.infrastructure.persistence.creator_decision_views import (
    CreatorDecisionConflict,
    CreatorDecisionNotFound,
)
from app.infrastructure.persistence.creator_drafts import CreatorDrafts, SaveDraft
from app.planning.draft_publication import LinkDraftPublication
from app.planning.models import ContentBrief
from app.planning.reel_briefs import PrepareBrief, ReelReference
from app.social.models import SocialAccount
from test_decision_outcome_integration import (
    _seed as seed_decision,  # pyright: ignore[reportPrivateUsage]
)
from test_draft_publication_integration import imported
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_reel_briefs import context


@pytest.mark.integration
@pytest.mark.asyncio
async def test_reference_confirmation_ownership_history_and_publication(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    foreign_creator, foreign_account, _, _ = await seed_decision(db)
    same_owner_account = uuid4()
    async with db.sessions.begin() as session:
        source = await session.get(SocialAccount, account)
        assert source
        session.add(
            SocialAccount(
                id=same_owner_account,
                creator_id=creator,
                platform=source.platform,
                external_account_id=str(same_owner_account),
                raw_payload={},
                fetched_at=source.fetched_at,
            )
        )
    own = await imported(db, account, timedelta(hours=2))
    foreign = await imported(db, foreign_account, timedelta(hours=1))
    cross_account = await imported(db, same_owner_account, timedelta(hours=1))
    service = CreatorDrafts(db.sessions)
    original = await service.use(creator, account, decision)
    async with db.sessions() as session:
        decision_before = await session.scalar(
            text(
                "SELECT md5(context_json::text || output_json::text) "
                "FROM decisions WHERE decision_id=:id"
            ),
            {"id": decision},
        )
    candidates = await service.references(creator, account, original.id)
    assert [item.content_item_id for item in candidates] == [own]
    candidate = candidates[0]
    assert set(candidate.model_dump()) == {
        "caption",
        "content_item_id",
        "reference_identity",
        "published_at",
        "permalink",
    }
    reference = ReelReference.model_validate(
        {
            **candidate.model_dump(exclude={"permalink", "caption"}),
            "topic": "Making a paper bookmark",
        }
    )
    supplied = context().model_copy(update={"reel_reference": reference})
    request = PrepareBrief(version=1, language="en", creator_context=supplied)
    preview = await service.prepare(creator, account, original.id, request)
    assert "topic" in preview.readiness.unresolved
    assert await service.prepare(creator, account, original.id, request) == preview
    assert await service.get(creator, account, original.id) == original
    for patch in (
        {"content_item_id": foreign},
        {"content_item_id": cross_account},
        {"content_item_id": uuid4()},
        {"reference_identity": "0" * 64},
        {"published_at": reference.published_at + timedelta(minutes=1)},
    ):
        invalid = supplied.model_copy(update={"reel_reference": reference.model_copy(update=patch)})
        with pytest.raises(CreatorDecisionConflict):
            await service.prepare(
                creator,
                account,
                original.id,
                request.model_copy(update={"creator_context": invalid}),
            )
        with pytest.raises(CreatorDecisionConflict):
            await service.save(
                creator,
                account,
                original.id,
                SaveDraft(
                    version=1,
                    concept=original.concept,
                    objective=original.objective,
                    hook=original.hook,
                    intended_content_format=original.intended_content_format,
                    creator_context=invalid,
                ),
            )
    with pytest.raises(CreatorDecisionNotFound):
        await service.references(foreign_creator, account, original.id)
    with pytest.raises(CreatorDecisionNotFound):
        await service.references(creator, same_owner_account, original.id)
    reference.topic_confirmed = True
    preview = await service.prepare(creator, account, original.id, request)
    assert preview.concept == reference.topic
    fields = preview.model_dump(exclude={"readiness"})
    saving = SaveDraft.model_validate({**fields, "version": 1})
    results = await asyncio.gather(
        service.save(creator, account, original.id, saving),
        service.save(creator, account, original.id, saving),
        return_exceptions=True,
    )
    assert sum(isinstance(result, CreatorDecisionConflict) for result in results) == 1
    saved = await service.get(creator, account, original.id)
    assert saved.version == 2 and saved.id == original.id
    assert saved.creator_context == supplied and saved.reference_state == "available"
    assert saved.publication is None and saved.publication_confirmed_at is None
    async with db.sessions.begin() as session:
        row = await session.get(ContentBrief, original.id)
        assert row and row.source_decision_id == decision and row.status == "draft"
        assert row.published_content_item_id is None
        assert (
            await session.scalar(
                text(
                    "SELECT md5(context_json::text || output_json::text) "
                    "FROM decisions WHERE decision_id=:id"
                ),
                {"id": decision},
            )
            == decision_before
        )
        for table in (
            "outbox_events",
            "decision_trial_publications",
            "content_semantic_annotations",
        ):
            assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 0
        await session.execute(
            text("""INSERT INTO decisions
            (decision_id, creator_id, social_account_id, context_fingerprint,
            decision_schema_version, status, context_json, model_context_json, output_json,
            producer_json, generated_at, attempt_count)
            SELECT :new, creator_id, social_account_id, context_fingerprint,
            decision_schema_version, status, context_json, model_context_json, output_json,
            producer_json, generated_at, attempt_count FROM decisions WHERE decision_id=:old"""),
            {"new": uuid4(), "old": decision},
        )
    assert await service.get(creator, account, original.id) == saved
    assert (
        await service.prepare(
            creator, account, original.id, request.model_copy(update={"version": 2})
        )
    ).concept == reference.topic
    with pytest.raises(CreatorDecisionConflict):
        await service.prepare(creator, account, original.id, request)
    publication = (await service.publications(creator, account, original.id))[0]
    assert publication.publication_identity != reference.reference_identity
    linked = await service.link(
        creator,
        account,
        original.id,
        LinkDraftPublication(
            content_item_id=own,
            publication_identity=publication.publication_identity,
            version=2,
            confirmed=True,
        ),
    )
    assert linked.publication and linked.creator_context == supplied
    assert await service.references(creator, account, original.id) == ()
    with pytest.raises(CreatorDecisionConflict):
        await service.prepare(
            creator, account, original.id, request.model_copy(update={"version": 3})
        )
    with pytest.raises(CreatorDecisionConflict):
        await service.save(creator, account, original.id, saving.model_copy(update={"version": 3}))
    async with db.sessions() as session:
        assert await session.scalar(text("SELECT count(*) FROM outbox_events")) == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_stale_reference_is_readable_but_cannot_be_reused(
    isolated_migration_db: MigrationDatabase,
):
    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    own = await imported(db, account, timedelta(hours=1))
    service = CreatorDrafts(db.sessions)
    original = await service.use(creator, account, decision)
    candidate = (await service.references(creator, account, original.id))[0]
    reference = ReelReference.model_validate(
        {
            **candidate.model_dump(exclude={"permalink", "caption"}),
            "topic": "Making a paper bookmark",
            "topic_confirmed": True,
        }
    )
    supplied = context().model_copy(update={"reel_reference": reference})
    fields = dict(
        concept="My manual title",
        objective="My authored message",
        hook="My opening",
        intended_content_format="Talking to camera",
    )
    saved = await service.save(
        creator,
        account,
        original.id,
        SaveDraft.model_validate({"version": 1, "creator_context": supplied, **fields}),
    )
    assert saved.concept == fields["concept"] and saved.production_plan is None
    async with db.sessions.begin() as session:
        item = await session.get(ContentItem, own)
        assert item and item.published_at
        item.published_at -= timedelta(minutes=1)
    stale = await service.get(creator, account, original.id)
    assert stale.creator_context == supplied and stale.reference_state == "unavailable"
    assert "reel_reference" in stale.readiness.unresolved
    with pytest.raises(CreatorDecisionConflict):
        await service.save(
            creator, account, original.id, SaveDraft.model_validate({"version": 2, **fields})
        )
    with pytest.raises(CreatorDecisionConflict):
        await service.prepare(
            creator,
            account,
            original.id,
            PrepareBrief(version=2, language="ru", creator_context=supplied),
        )
    removed = supplied.model_copy(update={"reel_reference": None})
    restored = await service.save(
        creator,
        account,
        original.id,
        SaveDraft.model_validate({"version": 2, "creator_context": removed, **fields}),
    )
    assert restored.reference_state is None and restored.hook == fields["hook"]
    # Confirmed publications can inspire another draft; references reserve nothing.
    publication = (await service.publications(creator, account, original.id))[0]
    await service.link(
        creator,
        account,
        original.id,
        LinkDraftPublication(
            content_item_id=own,
            publication_identity=publication.publication_identity,
            version=3,
            confirmed=True,
        ),
    )
    newer = uuid4()
    async with db.sessions.begin() as session:
        await session.execute(
            text("""INSERT INTO decisions
            (decision_id, creator_id, social_account_id, context_fingerprint,
            decision_schema_version, status, context_json, model_context_json, output_json,
            producer_json, generated_at, attempt_count)
            SELECT :new, creator_id, social_account_id, context_fingerprint,
            decision_schema_version, status, context_json, model_context_json, output_json,
            producer_json, generated_at, attempt_count FROM decisions WHERE decision_id=:old"""),
            {"new": newer, "old": decision},
        )
    second = await service.use(creator, account, newer)
    references = await service.references(creator, account, second.id)
    assert [item.content_item_id for item in references] == [own]
    assert await service.publications(creator, account, second.id) == ()
    async with db.sessions() as session:
        assert await session.scalar(select(ContentItem.id).where(ContentItem.id == own)) == own
