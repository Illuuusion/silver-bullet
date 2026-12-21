"""Real PostgreSQL generic draft lineage, currentness, ownership and edit contracts."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.decision.decision import DecisionStatus
from app.infrastructure.persistence.creator_decision_views import (
    CreatorDecisionConflict,
    CreatorDecisionNotFound,
    GetCreatorDecisionView,
)
from app.infrastructure.persistence.creator_drafts import CreatorDrafts, SaveDraft
from app.planning.models import ContentBrief
from test_decision_outcome_integration import (
    _seed as seed_decision,  # pyright: ignore[reportPrivateUsage]
)
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db


@pytest.mark.integration
@pytest.mark.asyncio
async def test_generic_draft_use_edit_lineage_and_history(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    other, other_account, experiment, _ = await seed_decision(db)
    drafts = CreatorDrafts(db.sessions)
    for owner, social, source in (
        (other, account, decision),
        (creator, other_account, decision),
        (creator, account, uuid4()),
    ):
        with pytest.raises(CreatorDecisionNotFound):
            await drafts.use(owner, social, source)
    with pytest.raises(CreatorDecisionConflict):
        await drafts.use(other, other_account, experiment)
    first = await drafts.use(creator, account, decision)
    assert first.hook == "" and first.version == 1
    assert (await drafts.use(creator, account, decision)).id == first.id
    async with db.sessions() as session:
        row = await session.scalar(select(ContentBrief).where(ContentBrief.id == first.id))
        assert row and row.source_decision_id == decision and row.creator_id == creator
        assert row.source_creator_profile_baseline_id is None
        assert row.published_content_item_id is None and row.status == "draft"
        for table in ("decision_dispositions", "decision_executions"):
            assert (
                await session.scalar(
                    text(f"SELECT count(*) FROM {table} WHERE decision_id = :id"), {"id": decision}
                )
                == 0
            )
    view = await GetCreatorDecisionView(db.sessions).current(creator, account, datetime.now(UTC))
    assert view.decision and view.decision.draft_id == first.id
    fields = dict(
        objective="An angle",
        concept="Working concept",
        hook="Opening question",
        intended_content_format="short_video",
        version=1,
    )
    saved = await drafts.save(creator, account, first.id, SaveDraft.model_validate(fields))
    assert saved.version == 2 and saved.concept == "Working concept"
    assert (await drafts.get(creator, account, first.id)) == saved
    with pytest.raises(CreatorDecisionConflict):
        await drafts.save(creator, account, first.id, SaveDraft.model_validate(fields))
    for owner, social in ((other, account), (creator, other_account)):
        with pytest.raises(CreatorDecisionNotFound):
            await drafts.get(owner, social, first.id)
        with pytest.raises(CreatorDecisionNotFound):
            await drafts.save(
                owner, social, first.id, SaveDraft.model_validate({**fields, "version": 2})
            )
    assert await drafts.list(other, other_account) == ()
    with pytest.raises(ValidationError):
        SaveDraft.model_validate({**fields, "concept": "   "})
    with pytest.raises(ValidationError):
        SaveDraft.model_validate({**fields, "objective": "x" * 501})
    with pytest.raises(ValidationError):
        SaveDraft.model_validate({**fields, "source_decision_id": uuid4()})
    # Database ownership and immutable provenance are independent of route checks.
    async with db.sessions.begin() as session:
        with pytest.raises(DBAPIError, match="brief provenance is immutable"):
            async with session.begin_nested():
                await session.execute(
                    text("UPDATE content_briefs SET creator_id = :other WHERE id = :id"),
                    {"other": other, "id": first.id},
                )
        with pytest.raises(DBAPIError, match="invalid brief Decision owner or mode"):
            async with session.begin_nested():
                await session.execute(
                    text(
                        """INSERT INTO content_briefs (id, creator_id, source_decision_id,
                        status, objective, concept, hook, intended_content_format)
                        VALUES (:id, :creator, :decision, 'draft', 'a', 'b', '',
                        'short_video')"""
                    ),
                    {"id": uuid4(), "creator": other, "decision": decision},
                )
    newer = uuid4()
    async with db.sessions.begin() as session:
        await session.execute(
            text("""
            INSERT INTO decisions (decision_id, creator_id, social_account_id, context_fingerprint,
              decision_schema_version, status, context_json, model_context_json, output_json,
              producer_json, generated_at, attempt_count)
            SELECT :new, creator_id, social_account_id, context_fingerprint,
              decision_schema_version,
              status, context_json, model_context_json, output_json, producer_json, generated_at,
              attempt_count FROM decisions WHERE decision_id = :old
        """),
            {"new": newer, "old": decision},
        )
    # Historical draft resumes; it does not become the current recommendation.
    assert (await drafts.use(creator, account, decision)).id == first.id
    assert (await drafts.get(creator, account, first.id)).version == 2
    current = await GetCreatorDecisionView(db.sessions).current(creator, account, datetime.now(UTC))
    assert current.decision and current.decision.decision_id == newer
    second = await drafts.use(creator, account, newer)
    assert second.id != first.id
    # Concurrent stale saves have exactly one winner.
    results = await asyncio.gather(
        *(
            drafts.save(creator, account, second.id, SaveDraft.model_validate(fields))
            for _ in range(2)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(result, CreatorDecisionConflict) for result in results) == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_unused_stale_generic_does_not_create_draft(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    async with db.sessions.begin() as session:
        await session.execute(
            text("""
            INSERT INTO decisions (decision_id, creator_id, social_account_id, context_fingerprint,
              decision_schema_version, status, context_json, model_context_json, output_json,
              producer_json, generated_at, attempt_count)
            SELECT :new, creator_id, social_account_id, context_fingerprint,
              decision_schema_version,
              status, context_json, model_context_json, output_json, producer_json, generated_at,
              attempt_count FROM decisions WHERE decision_id = :old
        """),
            {"new": uuid4(), "old": decision},
        )
    with pytest.raises(CreatorDecisionConflict):
        await CreatorDrafts(db.sessions).use(creator, account, decision)
    async with db.sessions() as session:
        assert await session.scalar(text("SELECT count(*) FROM content_briefs")) == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_generic_draft_session_routes_and_locale(
    isolated_migration_db: MigrationDatabase,
) -> None:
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
    _, foreign_account, foreign_decision, _ = await seed_decision(
        db, DecisionStatus.GENERIC_IDEATION
    )
    async with db.sessions.begin() as session:
        user = User()
        session.add(user)
        await session.flush()
        model = await session.get(Creator, creator)
        assert model
        model.owner_user_id = user.id
        model.preferred_language = "ru"
        await session.flush()
        issued = await IdentityService(SqlAlchemyIdentityRepository(session)).issue_session(user.id)
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        web_origin="http://test",
        session_dev_cookie_enabled=True,
    )
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session] = partial(_api_session, db)
    app.dependency_overrides[get_drafts] = lambda: CreatorDrafts(db.sessions)
    headers = {
        "X-Social-Account-Id": str(account),
        "Origin": "http://test",
        "X-CSRF-Token": csrf_token(issued.secret),
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            path = f"/api/v1/workspace/decisions/{decision}/use"
            assert (await client.post(path, headers=headers)).status_code == 401
            client.cookies.set("superapp_session_dev", issued.secret)
            assert (
                await client.post(path, headers={**headers, "X-CSRF-Token": "a" * 64})
            ).status_code == 403
            assert (
                await client.post(path, headers={**headers, "Origin": "http://foreign"})
            ).status_code == 403
            assert (
                await client.post(
                    path, headers={**headers, "X-Social-Account-Id": str(foreign_account)}
                )
            ).status_code == 404
            assert (
                await client.post(
                    f"/api/v1/workspace/decisions/{foreign_decision}/use", headers=headers
                )
            ).status_code == 404
            used = await client.post(path, headers=headers)
            assert used.status_code == 200
            projection = used.json()
            references_path = f"/api/v1/workspace/drafts/{projection['id']}/references"
            assert (await client.get(references_path, headers=headers)).status_code == 200
            assert (
                await client.get(
                    references_path,
                    headers={**headers, "X-Social-Account-Id": str(foreign_account)},
                )
            ).status_code == 404
            assert (await client.post(references_path, headers=headers)).status_code == 405
            assert projection["concept"] in (
                "Объясните привычный процесс",
                "Ответьте на частый вопрос",
                "Покажите простой приём",
            )
            assert projection["objective"] == projection["concept"]
            assert projection["intended_content_format"] == "Короткое видео"
            assert "source_decision_id" not in projection and "creator_id" not in projection
            assert (await client.post(path, headers=headers)).json()["id"] == projection["id"]
            prepare_path = f"/api/v1/workspace/drafts/{projection['id']}/prepare"
            preparation: dict[str, object] = {"version": 1, "language": "ru", "creator_context": {}}
            from datetime import timedelta

            from app.planning.reel_briefs import ReelReference
            from test_draft_publication_integration import imported

            await imported(db, account, timedelta(hours=1))
            candidate = (await client.get(references_path, headers=headers)).json()[0]
            reference = ReelReference.model_validate(
                {
                    **{
                        key: value
                        for key, value in candidate.items()
                        if key not in {"permalink", "caption"}
                    },
                    "topic": "Бумажный конверт своими руками",
                    "topic_confirmed": True,
                }
            )
            preparation["creator_context"] = {"reel_reference": reference.model_dump(mode="json")}
            assert (
                await client.post(
                    prepare_path, headers={**headers, "X-CSRF-Token": "b" * 64}, json=preparation
                )
            ).status_code == 403
            assert (
                await client.post(
                    prepare_path, headers={**headers, "Origin": "http://foreign"}, json=preparation
                )
            ).status_code == 403
            assert (
                await client.post(
                    prepare_path,
                    headers={**headers, "X-Social-Account-Id": str(foreign_account)},
                    json=preparation,
                )
            ).status_code == 404
            prepared = await client.post(prepare_path, headers=headers, json=preparation)
            assert prepared.status_code == 200
            assert prepared.json()["readiness"]["state"] == "INCOMPLETE"
            assert (
                await client.post(
                    prepare_path,
                    headers=headers,
                    json={**preparation, "creator_context": {"topic": "x" * 201}},
                )
            ).status_code == 422
            save_path = f"/api/v1/workspace/drafts/{projection['id']}/save"
            data = {
                key: projection[key]
                for key in ("version", "concept", "objective", "hook", "intended_content_format")
            }
            data["concept"] = "Правки автора"
            data["creator_context"] = preparation["creator_context"]
            assert (
                await client.post(
                    save_path, headers={**headers, "X-CSRF-Token": "b" * 64}, json=data
                )
            ).status_code == 403
            assert (
                await client.post(save_path, headers=headers, json={**data, "concept": " "})
            ).status_code == 422
            assert (
                await client.post(
                    save_path,
                    headers={**headers, "X-Social-Account-Id": str(foreign_account)},
                    json=data,
                )
            ).status_code == 404
            saved = await client.post(save_path, headers=headers, json=data)
            assert saved.status_code == 200 and saved.json()["version"] == 2
            assert (await client.post(save_path, headers=headers, json=data)).status_code == 409
            restored = await client.get(
                f"/api/v1/workspace/drafts/{projection['id']}", headers=headers
            )
            assert restored.json()["concept"] == "Правки автора"
            assert (
                await client.post(prepare_path, headers=headers, json=preparation)
            ).status_code == 409
            client.cookies.clear()
            assert (await client.get(references_path, headers=headers)).status_code == 401
            assert (
                await client.post(prepare_path, headers=headers, json=preparation)
            ).status_code == 401
            assert (await client.post(save_path, headers=headers, json=data)).status_code == 401
    finally:
        app.dependency_overrides.clear()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_generic_draft_concurrent_use_and_future_decision(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from datetime import timedelta

    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    service = CreatorDrafts(db.sessions)
    results = await asyncio.gather(
        *(service.use(creator, account, decision) for _ in range(2)), return_exceptions=True
    )
    successful = [result for result in results if not isinstance(result, BaseException)]
    assert successful
    assert len({result.id for result in successful}) == 1
    assert all(
        not isinstance(result, BaseException) or isinstance(result, CreatorDecisionConflict)
        for result in results
    )
    retry = await service.use(creator, account, decision)
    assert retry.id == successful[0].id
    async with db.sessions() as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM content_briefs WHERE source_decision_id = :id"),
                {"id": decision},
            )
            == 1
        )
    future_creator, future_account, future, _ = await seed_decision(
        db, DecisionStatus.GENERIC_IDEATION, available_at=datetime.now(UTC) + timedelta(days=1)
    )
    with pytest.raises(CreatorDecisionNotFound):
        await service.use(future_creator, future_account, future)
