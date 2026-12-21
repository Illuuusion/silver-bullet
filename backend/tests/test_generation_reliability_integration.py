"""Disposable generation failure recovery, stale versions and actual worker restart."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from os import environ
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from temporalio.client import Client
from temporalio.worker import Worker

from app.config import get_settings
from app.content.models import ContentItem
from app.creator_studio.contracts import Generate, SaveNote, StudioConflict, StudioGenerationError
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.infrastructure.persistence.studio_models import StudioJob
from app.social.models import SocialAccount, SocialConnection
from app.workflows.creator_studio import CreatorStudioWorkflow, StudioInput
from app.workflows.creator_studio_activities import StudioActivities, StudioLauncher
from test_creator_studio import script
from test_identity_integration import authenticate, signup
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def setup(db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch):
    issued = await signup(db)
    principal = await authenticate(db, issued)
    account = uuid4()
    async with db.sessions.begin() as session:
        session.add(
            SocialAccount(
                id=account,
                creator_id=principal.creator.id,
                platform="instagram",
                external_account_id=str(account),
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
        )
    settings = get_settings().model_copy(
        update={
            "creator_studio_enabled": True,
            "creator_studio_owner_id": issued.session.user_id,
        }
    )
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    monkeypatch.setattr("app.workflows.creator_studio_activities.get_settings", lambda: settings)
    return CreatorStudio(db.sessions), replace(principal, social_account_id=account)


class Model:
    calls = 0
    error: Exception | None = None

    async def script(self, context: dict[str, object]):
        self.calls += 1
        if self.error:
            raise self.error
        return script(), "a" * 64

    async def interpret(self, context: dict[str, object], frames: list[str]) -> Any:
        raise AssertionError("No media processing authorized")


@pytest.mark.parametrize(
    "code",
    [
        "model_timeout",
        "ollama_unavailable",
        "model_response_incomplete",
        "invalid_source_reference",
    ],
)
async def test_failed_generation_keeps_note_and_explicit_retry_is_unique(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
) -> None:
    db = isolated_migration_db
    service, actor = await setup(db, monkeypatch)
    note = await service.save_note(actor, SaveNote(note="Synthetic original idea", language="en"))
    command = Generate(command_id=uuid4(), version=1)
    job = await service.generate(actor, note["id"], command)
    with pytest.raises(StudioConflict, match="already_processing"):
        await service.generate(actor, note["id"], Generate(command_id=uuid4(), version=1))
    model = Model()
    model.error = StudioGenerationError(code)
    activity = StudioActivities(service, model)
    assert await activity.execute(StudioInput(job_id=job["id"])) == "failed"
    async with db.sessions() as session:
        saved = await session.get(StudioJob, job["id"])
        assert saved and saved.error == code
    assert (await service.detail(actor, note["id"]))["note"] == note["note"]
    assert not (await service.detail(actor, note["id"]))["revisions"]
    assert (await service.generate(actor, note["id"], command))["id"] == job["id"]
    retry = await service.generate(actor, note["id"], Generate(command_id=uuid4(), version=1))
    model.error = None
    assert await activity.execute(StudioInput(job_id=retry["id"])) == "done"
    assert await activity.execute(StudioInput(job_id=retry["id"])) == "done"
    assert len((await service.detail(actor, note["id"]))["revisions"]) == 1


async def test_commit_rechecks_duration_even_if_adapter_is_bypassed(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, actor = await setup(isolated_migration_db, monkeypatch)
    text = "Show the plant for 30 seconds"
    note = await service.save_note(actor, SaveNote(note=text, language="en"))
    queued = await service.generate(actor, note["id"], Generate(command_id=uuid4(), version=1))
    job = await service.load_job(queued["id"])
    assert job
    output = script(job.request)
    with pytest.raises(StudioGenerationError, match="intent_"):
        await service.complete_script(job, output, "a" * 64)
    detail = await service.detail(actor, note["id"])
    assert not detail["revisions"] and detail["note"] == text


@pytest.mark.parametrize("coverage", ["missing", "unmet", "invalid"])
async def test_commit_keeps_semantics_unverified_despite_optional_metadata_errors(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch, coverage: str
) -> None:
    service, actor = await setup(isolated_migration_db, monkeypatch)
    note = await service.save_note(actor, SaveNote(note="Water the plant", language="en"))
    queued = await service.generate(actor, note["id"], Generate(command_id=uuid4(), version=1))
    job = await service.load_job(queued["id"])
    assert job
    output = script(job.request)
    if coverage == "missing":
        output.intent_coverage = []
    elif coverage == "unmet":
        output.intent_coverage[0].status = "unmet"
    else:
        output.intent_coverage[0].field = "scenes.19.action"
    await service.complete_script(job, output, "a" * 64)
    review = (await service.detail(actor, note["id"]))["revisions"][0]["provenance"][
        "intent_review"
    ]
    assert review["semantic"] == "unverified"
    assert review["status"] == "needs_editorial_review"
    assert review["requirements"][0]["quote"] == note["note"]
    assert review["informational"]["coverage_pointers"] in {"not_provided", "invalid"}


async def test_changed_note_cannot_commit_old_generation(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_migration_db
    service, actor = await setup(db, monkeypatch)
    note = await service.save_note(actor, SaveNote(note="Original", language="en"))
    job = await service.generate(actor, note["id"], Generate(command_id=uuid4(), version=1))
    original = await service.load_job(job["id"])
    assert original
    await service.save_note(actor, SaveNote(note="Changed", language="en", version=1), note["id"])
    with pytest.raises(StudioConflict, match="stale_note_revision"):
        await service.complete_script(original, script(), "a" * 64)
    model = Model()
    assert await StudioActivities(service, model).execute(StudioInput(job_id=job["id"])) == "failed"
    assert model.calls == 0
    assert not (await service.detail(actor, note["id"]))["revisions"]
    assert (await service.detail(actor, note["id"]))["note"] == "Changed"


async def test_changed_account_generation_is_fenced_without_oauth(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_migration_db
    service, actor = await setup(db, monkeypatch)
    async with db.sessions.begin() as session:
        session.add(
            SocialConnection(
                creator_id=actor.creator.id,
                provider="instagram",
                social_account_id=actor.social_account_id,
                status="disconnected",
                granted_scopes=[],
                authorization_generation=1,
            )
        )
    note = await service.save_note(actor, SaveNote(note="Synthetic idea", language="en"))
    queued = await service.generate(actor, note["id"], Generate(command_id=uuid4(), version=1))
    async with db.sessions.begin() as session:
        await session.execute(
            update(SocialConnection)
            .where(
                SocialConnection.social_account_id == actor.social_account_id,
            )
            .values(authorization_generation=2)
        )
    model = Model()
    assert (
        await StudioActivities(service, model).execute(StudioInput(job_id=queued["id"])) == "failed"
    )
    assert model.calls == 0
    async with db.sessions() as session:
        row = await session.get(StudioJob, queued["id"])
        assert row and row.error == "stale_account_revision"
    assert not (await service.detail(actor, note["id"]))["revisions"]


@pytest.mark.parametrize("bad_namespace", ["foreign_content", "owned_profile"])
async def test_foreign_profile_is_not_selected_and_wrong_namespace_cannot_commit(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
    bad_namespace: str,
) -> None:
    db = isolated_migration_db
    service, actor = await setup(db, monkeypatch)
    other, owned_item, foreign_item = uuid4(), uuid4(), uuid4()
    assert actor.social_account_id
    async with db.sessions.begin() as session:
        session.add(
            SocialAccount(
                id=other,
                creator_id=actor.creator.id,
                platform="instagram",
                external_account_id=str(other),
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
        )
        await session.flush()
        for scope, item, caption in [
            (actor.social_account_id, owned_item, "Own desk in daylight"),
            (other, foreign_item, "FOREIGN_PRIVATE_CAPTION"),
        ]:
            session.add(
                ContentItem(
                    id=item,
                    social_account_id=scope,
                    platform="instagram",
                    kind="short_video",
                    external_content_id=str(item),
                    caption=caption,
                    raw_payload={},
                    fetched_at=datetime.now(UTC),
                )
            )
    owned_profile = None
    for scope, item in [(actor.social_account_id, owned_item), (other, foreign_item)]:
        selected = replace(actor, social_account_id=scope)
        queued = await service.analyze(selected, scope, [item])
        profile_job = await service.load_job(queued[0]["id"])
        assert profile_job
        source = await service.profile_input(profile_job)
        await service.complete_profile(
            profile_job,
            source,
            {
                "schema": "reel-profile-v1",
                "readiness": "metadata_only",
                "source": source["identity"],
                "observations": {},
                "ai_hypotheses": {
                    **{
                        key: None
                        for key in (
                            "visual_description",
                            "theme",
                            "hook",
                            "story_structure",
                            "filming_style",
                            "editing_characteristics",
                            "cta",
                        )
                    },
                    "unknown_fields": [],
                },
                "missing": ["video_frames", "transcript", "ocr"],
                "statistical_facts": [],
                "limitations": ["Synthetic fixture"],
                "provenance": {"kind": "synthetic_fixture"},
                "evidence_references": [str(item)],
            },
            "metadata_only",
        )
        if item == owned_item:
            async with db.sessions() as session:
                saved_job = await session.get(StudioJob, profile_job.id)
                assert saved_job
                owned_profile = saved_job.result_id
    assert owned_profile
    note = await service.save_note(actor, SaveNote(note="Show the desk", language="en"))
    queued = await service.generate(actor, note["id"], Generate(command_id=uuid4(), version=1))
    job = await service.load_job(queued["id"])
    assert job
    assert [entry["content_id"] for entry in job.request["sources"]] == [str(owned_item)]
    assert "FOREIGN_PRIVATE_CAPTION" not in json.dumps(job.request)
    bad_id = foreign_item if bad_namespace == "foreign_content" else owned_profile
    with pytest.raises(StudioGenerationError, match="invalid_source_reference"):
        await service.complete_script(
            job, script().model_copy(update={"reference_ids": [bad_id]}), "a" * 64
        )
    assert not (await service.detail(actor, note["id"]))["revisions"]
    await service.complete_script(job, script(), "a" * 64)
    detail = await service.detail(actor, note["id"])
    assert detail["revisions"][0]["personalization"] == "not_personalized_by_video"


async def test_persistence_error_is_typed_and_keeps_original_note(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.exc import SQLAlchemyError

    db = isolated_migration_db
    service, actor = await setup(db, monkeypatch)
    note = await service.save_note(actor, SaveNote(note="Original synthetic note", language="en"))
    queued = await service.generate(actor, note["id"], Generate(command_id=uuid4(), version=1))

    async def unavailable(*args: Any, **kwargs: Any) -> None:
        raise SQLAlchemyError("PRIVATE_SYNTHETIC_SQL_PARAMETERS")

    monkeypatch.setattr(service, "complete_script", unavailable)
    assert (
        await StudioActivities(service, Model()).execute(StudioInput(job_id=queued["id"]))
        == "failed"
    )
    async with db.sessions() as session:
        saved = await session.get(StudioJob, queued["id"])
        assert saved and saved.error == "persistence_failed"
    detail = await service.detail(actor, note["id"])
    assert detail["note"] == note["note"] and not detail["revisions"]


@pytest.mark.temporal_integration
async def test_worker_restart_retries_without_duplicate_or_private_history(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires disposable Temporal")
    db = isolated_migration_db
    service, actor = await setup(db, monkeypatch)
    note = await service.save_note(actor, SaveNote(note="PRIVATE_SYNTHETIC_NOTE", language="en"))
    job = await service.generate(actor, note["id"], Generate(command_id=uuid4(), version=1))
    failed = asyncio.Event()

    class RestartModel(Model):
        async def script(self, context: dict[str, object]):
            self.calls += 1
            if self.calls == 1:
                failed.set()
                raise RuntimeError("PRIVATE_SYNTHETIC_EXCEPTION")
            return script(), "a" * 64

    model = RestartModel()
    activities = StudioActivities(service, model)
    client = await Client.connect(environ.get("TEST_TEMPORAL_ADDRESS", "127.0.0.1:7233"))
    queue = f"generation-restart-{uuid4()}"
    async with Worker(
        client,
        task_queue=queue,
        workflows=[CreatorStudioWorkflow],
        activities=[activities.execute, activities.fail],
    ):
        identity = await StudioLauncher(client, queue).start(StudioInput(job_id=job["id"]))
        await asyncio.wait_for(failed.wait(), 15)
    # The first worker has stopped. A fresh worker consumes the durable retry.
    async with Worker(
        client,
        task_queue=queue,
        workflows=[CreatorStudioWorkflow],
        activities=[activities.execute, activities.fail],
    ):
        await asyncio.wait_for(client.get_workflow_handle(identity).result(), 20)
    assert model.calls == 2
    assert len((await service.detail(actor, note["id"]))["revisions"]) == 1
    async with db.sessions() as session:
        assert (
            await session.scalar(select(StudioJob.state).where(StudioJob.id == job["id"]))
            == "completed"
        )
    history = (await client.get_workflow_handle(identity).fetch_history()).to_json()
    assert "PRIVATE_SYNTHETIC_NOTE" not in history and "PRIVATE_SYNTHETIC_EXCEPTION" not in history
