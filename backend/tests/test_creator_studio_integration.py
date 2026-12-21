"""Disposable PostgreSQL command idempotency, revisions, cancellation and owner fences."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from app.config import get_settings
from app.content.models import ContentItem, ContentKind
from app.creator_studio.contracts import (
    Generate,
    ReelInterpretation,
    SaveNote,
    Script,
    StudioConflict,
    StudioUnavailable,
)
from app.identity.models import UserSession
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.infrastructure.persistence.studio_models import StudioJob
from app.social.models import SocialAccount, SocialPlatform
from app.workflows.creator_studio import StudioInput
from app.workflows.creator_studio_activities import StudioActivities
from test_creator_studio import script
from test_identity_integration import authenticate, signup
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_multi_user_queue_is_atomic_and_one_user_cannot_fill_it(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    principals = [
        await authenticate(db, await signup(db, f"team-{index}@example.com")) for index in range(6)
    ]
    settings = get_settings().model_copy(update={"creator_studio_multi_user_enabled": True})
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    service = CreatorStudio(db.sessions)
    notes = [
        await service.save_note(principal, SaveNote(note="My own idea", language="ru"))
        for principal in principals
    ]
    results = await asyncio.gather(
        *(
            service.generate(principal, note["id"], Generate(command_id=uuid4(), version=1))
            for principal, note in zip(principals, notes, strict=True)
        ),
        return_exceptions=True,
    )
    admitted = [index for index, result in enumerate(results) if isinstance(result, dict)]
    refused = [index for index, result in enumerate(results) if isinstance(result, StudioConflict)]
    assert len(admitted) == 5 and len(refused) == 1
    assert str(results[refused[0]]) == "queue_full"
    released = admitted[1]
    released_job = cast(dict[str, object], results[released])
    await service.cancel(principals[released], cast(UUID, released_job["id"]))
    first = admitted[0]
    extra = await service.save_note(principals[first], SaveNote(note="Another idea", language="ru"))
    with pytest.raises(StudioConflict, match="queue_full"):
        await service.generate(
            principals[first], extra["id"], Generate(command_id=uuid4(), version=1)
        )
    # A sixth owner can now submit; a rejected command did not consume their capacity.
    last = refused[0]
    await service.generate(
        principals[last], notes[last]["id"], Generate(command_id=uuid4(), version=1)
    )


async def test_revision_history_and_authorization(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    issued = await signup(db)
    principal = await authenticate(db, issued)
    settings = get_settings().model_copy(update={"creator_studio_owner_id": issued.session.user_id})
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    service = CreatorStudio(db.sessions)
    note = await service.save_note(principal, SaveNote(note="A plant", language="en"))
    note_id = cast(UUID, note["id"])
    command = Generate(command_id=uuid4(), version=1)
    first, again = await asyncio.gather(
        *(service.generate(principal, note_id, command) for _ in range(2))
    )
    assert first["id"] == again["id"]
    with pytest.raises(StudioConflict):
        await service.generate(principal, note_id, command.model_copy(update={"feedback": "other"}))
    job = await service.load_job(first["id"])
    assert job is not None and job.request["personalization"] == "not_personalized_by_video"
    await service.complete_script(job, script(), "a" * 64)
    await service.complete_script(job, script(), "a" * 64)  # activity acknowledgement loss
    detail = await service.detail(principal, note_id)
    assert len(detail["revisions"]) == 1
    revision = detail["revisions"][0]
    edit = Generate(
        command_id=uuid4(), version=1, feedback="Shorter", parent_revision=revision["id"]
    )
    result = await service.generate(principal, note_id, edit)
    edit_job = await service.load_job(result["id"])
    assert edit_job is not None and edit_job.request["previous"] == script().model_dump(mode="json")
    await service.complete_script(edit_job, script(edit_job.request), "a" * 64)
    reopened = await service.detail(principal, note_id)
    assert [row["version"] for row in reopened["revisions"]] == [1, 2]
    assert reopened["revisions"][1]["parent_id"] == revision["id"]
    assert reopened["revisions"][0] == revision
    async with db.sessions.begin() as session:
        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(text("UPDATE studio_script_revisions SET version=5"))
    outsider = await authenticate(db, await signup(db, "other@example.com"))
    with pytest.raises(StudioUnavailable):
        await service.detail(outsider, note_id)
    async with db.sessions.begin() as session:
        await session.execute(
            update(UserSession)
            .where(UserSession.id == issued.session.id)
            .values(revoked_at=text("clock_timestamp()"))
        )
    with pytest.raises(StudioUnavailable):
        await service.detail(principal, note_id)


async def test_cancel_prevents_commit(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    issued = await signup(db)
    principal = await authenticate(db, issued)
    settings = get_settings().model_copy(update={"creator_studio_owner_id": issued.session.user_id})
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    service = CreatorStudio(db.sessions)
    note = await service.save_note(principal, SaveNote(note="A note", language="ru"))
    result = await service.generate(principal, note["id"], Generate(command_id=uuid4(), version=1))
    job = await service.load_job(result["id"])
    assert job is not None
    await service.cancel(principal, job.id)
    await service.complete_script(job, script(), "a" * 64)
    assert not (await service.detail(principal, note["id"]))["revisions"]
    async with db.sessions() as session:
        assert (
            await session.scalar(select(StudioJob.state).where(StudioJob.id == job.id))
            == "canceled"
        )


async def test_metadata_only_and_one_failed_reel_do_not_block_others(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    issued = await signup(db)
    principal = await authenticate(db, issued)
    settings = get_settings().model_copy(
        update={
            "creator_studio_owner_id": issued.session.user_id,
            "creator_processing_enabled": True,
        }
    )
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    monkeypatch.setattr("app.workflows.creator_studio_activities.get_settings", lambda: settings)
    service = CreatorStudio(db.sessions)
    account, first_id, second_id = uuid4(), uuid4(), uuid4()
    async with db.sessions.begin() as session:
        session.add(
            SocialAccount(
                id=account,
                creator_id=principal.creator.id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account),
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
        )
        await session.flush()
        for item_id in (first_id, second_id):
            session.add(
                ContentItem(
                    id=item_id,
                    social_account_id=account,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=str(item_id),
                    kind=ContentKind.SHORT_VIDEO,
                    caption="A source caption",
                    raw_payload={},
                    fetched_at=datetime.now(UTC),
                )
            )

    class Model:
        calls = 0

        async def script(self, context: dict[str, object]) -> tuple[Script, str]:
            raise AssertionError("Not a script job")

        async def interpret(
            self, context: dict[str, object], frames: list[str]
        ) -> tuple[ReelInterpretation, str]:
            assert not frames
            self.calls += 1
            if self.calls == 1:
                raise StudioUnavailable("inference_unavailable")
            return ReelInterpretation(
                visual_description="Untrusted guess",
                theme="A plant",
                hook=None,
                story_structure=None,
                filming_style=None,
                editing_characteristics=None,
                cta=None,
                unknown_fields=["video"],
            ), "a" * 64

    activities = StudioActivities(service, Model())
    jobs = await service.analyze(principal, account, [first_id, second_id])
    assert await activities.execute(StudioInput(job_id=jobs[0]["id"])) == "failed"
    assert await activities.execute(StudioInput(job_id=jobs[1]["id"])) == "done"
    summary = await service.reels(principal, account)
    assert summary["total_imported"] == 2 and summary["completed"] == 0
    assert summary["profiles"] == 1 and summary["downloaded"] == 0
    states = {row["content_id"]: row for row in summary["items"]}
    assert states[str(first_id)]["analysis_state"] == "failed"
    metadata = states[str(second_id)]
    assert metadata["analysis_state"] == "metadata_only"
    assert metadata["profile"]["ai_hypotheses"]["visual_description"] is None
    retry = await service.analyze(principal, account, [first_id])
    assert retry[0]["id"] != jobs[0]["id"]
    assert await activities.execute(StudioInput(job_id=retry[0]["id"])) == "done"
    replay = await service.analyze(principal, account, [second_id])
    assert replay[0]["id"] == jobs[1]["id"]
    settings = settings.model_copy(update={"stt_model_path": Path("/synthetic/new-model")})
    enriched = await service.analyze(principal, account, [second_id])
    assert enriched[0]["id"] != jobs[1]["id"]
