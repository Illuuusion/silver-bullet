"""Synthetic providers and disposable PostgreSQL prove account boundaries end to end."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import cast
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.api.browser_connections import get_browser_persistence
from app.config import get_settings
from app.content.models import ContentItem, ContentKind, ContentMediaAsset
from app.creator_studio.contracts import Generate, SaveNote, StudioUnavailable
from app.identity.models import AuthIdentity, WorkspacePreference
from app.identity.security import csrf_token
from app.infrastructure.database import get_session
from app.infrastructure.oauth_local import InMemoryOAuthStateStore
from app.infrastructure.persistence.account_center import (
    AccountUnavailable,
    list_accounts,
    resolve_account,
)
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.infrastructure.persistence.recent_imports import SqlAlchemyRecentImportUnitOfWork
from app.infrastructure.persistence.runtime_state import VaultSecret
from app.infrastructure.platforms.instagram.mock_content import MockInstagramContentProvider
from app.infrastructure.reel_thumbnails import ReadReelThumbnail
from app.main import app
from app.social.application.browser_connections import BrowserSocialConnections
from app.social.application.connection_dtos import ProviderIdentity
from app.social.application.connections import StartSocialConnection
from app.social.application.content_listing_dtos import ContentPage
from app.social.application.recent_import import RecentContentImport
from app.social.import_models import RecentContentImport as ImportRow
from app.social.models import SocialAccount, SocialConnection
from test_browser_connections_integration import BASIC, INSIGHTS, PrincipalProvider, connect, setup
from test_creator_studio import script
from test_identity_integration import authenticate, signup
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_reel_thumbnails_integration import Storage

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_two_connections_scoped_studio_jobs_and_credentials(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    first_service, actor, vault, first_provider, persistence, issued = await setup(db)
    principal = await authenticate(db, issued)
    settings = get_settings().model_copy(update={"creator_studio_owner_id": actor.user_id})
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    studio = CreatorStudio(db.sessions)
    # A note written before the first connection survives under the same UUID.
    legacy = await studio.save_note(principal, SaveNote(note="Before connecting", language="en"))
    first = await connect(first_service, actor, first_provider)
    assert first.connection_id and first.social_account_id
    principal_a = replace(principal, social_account_id=first.social_account_id)
    assert (await studio.detail(principal_a, cast(UUID, legacy["id"])))[
        "note"
    ] == "Before connecting"
    async with db.sessions() as session:
        connection_a = await session.get(SocialConnection, first.connection_id)
        assert connection_a
        original_ref = connection_a.access_token_secret_ref
        original_generation = connection_a.authorization_generation
        identities = await session.scalar(select(func.count()).select_from(AuthIdentity))

    provider_b = PrincipalProvider(
        "second-resource",
        ProviderIdentity(subject_id="second-subject", issuer="mock-instagram-app"),
    )
    states = InMemoryOAuthStateStore()
    second_service = BrowserSocialConnections(
        StartSocialConnection(provider_b, states, state_ttl=timedelta(minutes=5)),
        provider_b,
        provider_b,
        states,
        persistence,
        redirect_uri="https://app.test/connect/instagram/callback",
        basic_scope=BASIC,
        insights_scope=INSIGHTS,
    )

    async def add(service: BrowserSocialConnections, provider: PrincipalProvider):
        start = await service.start(actor, add_new=True)
        code = parse_qs(urlsplit(provider.consent(start.state)).query)["code"][0]
        return await service.complete(actor, state=start.state, code=code)

    second = await add(second_service, provider_b)
    assert second.social_account_id and second.connection_id
    assert second.social_account_id != first.social_account_id
    assert second.connection_id != first.connection_id
    again = await add(second_service, provider_b)
    assert again.social_account_id == second.social_account_id
    assert again.authorization_generation == second.authorization_generation
    principal_b = replace(principal, social_account_id=second.social_account_id)
    async with db.sessions() as session:
        a = await session.get(SocialConnection, first.connection_id)
        b = await session.get(SocialConnection, second.connection_id)
        assert a and b and a.access_token_secret_ref == original_ref
        assert a.authorization_generation == original_generation
        assert a.access_token_secret_ref != b.access_token_secret_ref
        assert await session.scalar(select(func.count()).select_from(SocialAccount)) == 2
        assert await session.scalar(select(func.count()).select_from(AuthIdentity)) == identities
        assert await session.scalar(select(func.count()).select_from(VaultSecret)) == 2
        assert (
            len(
                cast(
                    list[object], (await list_accounts(session, principal, persistence))["accounts"]
                )
            )
            == 2
        )
        with pytest.raises(AccountUnavailable):
            await resolve_account(session, principal)  # never chooses "latest"

    content_a, content_b = uuid4(), uuid4()
    async with db.sessions.begin() as session:
        for content, account in (
            (content_a, first.social_account_id),
            (content_b, second.social_account_id),
        ):
            session.add(
                ContentItem(
                    id=content,
                    social_account_id=account,
                    platform="instagram",
                    external_content_id=str(content),
                    kind=ContentKind.SHORT_VIDEO,
                    caption="Synthetic source",
                    raw_payload={},
                    fetched_at=datetime.now(UTC),
                )
            )
    storage = Storage()
    async with db.sessions.begin() as session:
        session.add(
            ContentMediaAsset(
                content_item_id=content_a,
                media_kind="image",
                acquisition_state="stored",
                storage_key="cover",
                content_type="image/jpeg",
                byte_size=len(storage.objects["cover"]),
                sha256=sha256(storage.objects["cover"]).hexdigest(),
            )
        )
    reader = ReadReelThumbnail(storage, db.sessions)
    assert await reader.execute(actor.creator_id, content_a, second.social_account_id) is None
    assert not storage.calls
    assert await reader.execute(actor.creator_id, content_a, first.social_account_id) == (
        b"provider-cover",
        "image/jpeg",
    )
    # Real profile jobs and immutable results for both accounts.
    for principal_scope, account, content in (
        (principal_a, first.social_account_id, content_a),
        (principal_b, second.social_account_id, content_b),
    ):
        queued = (await studio.analyze(principal_scope, account, [content]))[0]
        job = await studio.load_job(queued["id"])
        assert job and job.social_account_id == account
        source = await studio.profile_input(job)
        await studio.complete_profile(
            job,
            source,
            {
                "schema": "reel-profile-v1",
                "readiness": "metadata_only",
                "source": source["identity"],
                "observations": {},
                "ai_hypotheses": {
                    "visual_description": None,
                    "theme": "Synthetic source",
                    "hook": None,
                    "story_structure": None,
                    "filming_style": None,
                    "editing_characteristics": None,
                    "cta": None,
                    "unknown_fields": ["video"],
                },
                "missing": ["video"],
                "statistical_facts": [],
                "limitations": ["Synthetic"],
                "provenance": {"provider": "synthetic"},
                "evidence_references": [str(content)],
            },
            "metadata_only",
        )
    note_a = await studio.save_note(principal_a, SaveNote(note="Synthetic source A", language="en"))
    note_b = await studio.save_note(principal_b, SaveNote(note="Synthetic source B", language="ru"))
    assert note_a["social_account_id"] == first.social_account_id
    assert [note["id"] for note in (await studio.history(principal_b))["notes"]] == [note_b["id"]]
    for call in (
        studio.detail(principal_b, note_a["id"]),
        studio.save_note(
            principal_b, SaveNote(note="Intrusion", language="en", version=1), note_a["id"]
        ),
        studio.delete_note(principal_b, note_a["id"]),
        studio.analyze(principal_b, second.social_account_id, [content_a]),
    ):
        with pytest.raises(StudioUnavailable):
            await call
    generation = await studio.generate(
        principal_a, note_a["id"], Generate(command_id=uuid4(), version=1)
    )
    job = await studio.load_job(generation["id"])
    assert job and {source["content_id"] for source in job.request["sources"]} == {str(content_a)}
    with pytest.raises(StudioUnavailable):
        await studio.cancel(principal_b, job.id)
    # Switching preference while Gemma is running cannot relocate its result.
    async with db.sessions.begin() as session:
        session.add(
            WorkspacePreference(user_id=actor.user_id, social_account_id=second.social_account_id)
        )
    await studio.complete_script(job, script(), "a" * 64)
    assert len((await studio.detail(principal_a, note_a["id"]))["revisions"]) == 1
    assert not (await studio.detail(principal_b, note_b["id"]))["revisions"]
    async with db.sessions() as session:
        restored = await list_accounts(session, await authenticate(db, issued), persistence)
        assert restored["active_account_id"] == second.social_account_id
    # Empty provider pages still retain separate resumable cursors per account.
    catalog_provider = MockInstagramContentProvider(observed_at=datetime.now(UTC))

    async def catalog_page(
        access_token: str,
        provider_account_id: str,
        *,
        cursor: str | None = None,
        page_size: int | None = None,
    ) -> ContentPage:
        return ContentPage(items=(), next_cursor=f"synthetic-checkpoint:{provider_account_id}")

    monkeypatch.setattr(catalog_provider, "list_content_page", catalog_page)
    catalog = RecentContentImport(
        vault,
        catalog_provider,
        SqlAlchemyRecentImportUnitOfWork(db.sessions),
        basic_scope=BASIC,
        insights_scope=INSIGHTS,
    )
    checkpoints: dict[UUID, str | None] = {}
    for account_id in (first.social_account_id, second.social_account_id):
        run = await catalog.start(
            actor.creator_id, account_id, catalog_only=True, full_history=True
        )
        assert run.import_id
        await catalog.page(run.import_id, 0)
        await catalog.pause(actor.creator_id, account_id)
        async with db.sessions() as session:
            row = await session.get(ImportRow, run.import_id)
            assert row and row.social_account_id == account_id and row.checkpoint_at
            checkpoints[account_id] = row.next_cursor
    assert all(checkpoints.values()) and len(set(checkpoints.values())) == 2
    await persistence.disconnect(actor, "instagram", second.connection_id)
    assert await vault.retrieve(cast(str, original_ref)) == "mock-provider-credential"
    assert (await studio.detail(principal_a, note_a["id"]))["revisions"]
    assert (await studio.detail(principal_b, note_b["id"]))["note"]
    async with db.sessions.begin() as session:
        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(
                    text("UPDATE studio_notes SET social_account_id=:account WHERE id=:note"),
                    {"account": second.social_account_id, "note": note_a["id"]},
                )


async def test_browser_account_scope_origin_csrf_and_foreign_ids(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_migration_db
    service, actor, _, provider, persistence, issued = await setup(db)
    first = await connect(service, actor, provider)
    outsider = await authenticate(db, await signup(db, "outsider@example.com"))
    async with db.sessions() as session:
        with pytest.raises(AccountUnavailable):
            await resolve_account(session, outsider, first.social_account_id)
    monkeypatch.setenv("APP_WEB_ORIGIN", "https://localhost")
    monkeypatch.setenv("APP_CREATOR_STUDIO_ENABLED", "true")
    monkeypatch.setenv("APP_LLM_PROVIDER", "disabled")
    monkeypatch.setenv("APP_CREATOR_STUDIO_OWNER_ID", str(actor.user_id))
    get_settings.cache_clear()

    async def session_dependency():
        async with db.sessions() as value:
            yield value

    app.dependency_overrides[get_session] = session_dependency
    app.dependency_overrides[get_browser_persistence] = lambda: persistence
    monkeypatch.setattr(
        "app.api.routes.creator_studio.CreatorStudio", lambda: CreatorStudio(db.sessions)
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://localhost",
            cookies={"__Host-superapp_session": issued.secret},
        ) as client:
            headers = {
                "Origin": "https://localhost",
                "X-CSRF-Token": csrf_token(issued.secret),
                "X-Social-Account-Id": str(first.social_account_id),
            }
            select_path = f"/api/v1/workspace/accounts/{first.social_account_id}/select"
            assert (await client.post(select_path)).status_code == 403
            assert (
                await client.post(
                    select_path, headers={**headers, "Origin": "https://foreign.invalid"}
                )
            ).status_code == 403
            assert (await client.post(select_path, headers=headers)).status_code == 200
            assert (
                await client.post(f"/api/v1/workspace/accounts/{uuid4()}/select", headers=headers)
            ).status_code == 404
            assert (await client.get("/api/v1/workspace/accounts")).json()[
                "active_account_id"
            ] == str(first.social_account_id)
            assert (
                await client.get(
                    "/api/v1/workspace/studio/history",
                    headers={"X-Social-Account-Id": str(uuid4())},
                )
            ).status_code == 404
            assert (
                await client.get(
                    f"/api/v1/workspace/content/{uuid4()}/thumbnail",
                    headers={"X-Social-Account-Id": str(uuid4())},
                )
            ).status_code == 404
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


@pytest.mark.temporal_integration
async def test_temporal_generation_keeps_original_account_after_switch(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from os import environ
    from typing import Any

    from temporalio.client import Client
    from temporalio.worker import Worker

    from app.workflows.creator_studio import CreatorStudioWorkflow, StudioInput
    from app.workflows.creator_studio_activities import StudioActivities, StudioLauncher

    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires disposable Temporal")
    db = isolated_migration_db
    service, actor, _, provider, _, issued = await setup(db)
    first = await connect(service, actor, provider)
    assert first.social_account_id
    principal = await authenticate(db, issued)
    principal_a = replace(principal, social_account_id=first.social_account_id)
    second_id = uuid4()
    async with db.sessions.begin() as session:
        session.add(
            SocialAccount(
                id=second_id,
                creator_id=actor.creator_id,
                platform="instagram",
                external_account_id="synthetic-temporal-b",
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
        )
    principal_b = replace(principal, social_account_id=second_id)
    settings = get_settings().model_copy(
        update={"creator_studio_owner_id": actor.user_id, "creator_studio_enabled": True}
    )
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    monkeypatch.setattr("app.workflows.creator_studio_activities.get_settings", lambda: settings)
    entered, release = asyncio.Event(), asyncio.Event()

    class Model:
        async def script(self, context: dict[str, object]):
            assert context["social_account_id"] == str(first.social_account_id)
            assert context["note"] == "Temporal note A"
            entered.set()
            await release.wait()
            return script(), "a" * 64

        async def interpret(self, context: dict[str, object], frames: list[str]) -> Any:
            raise AssertionError("No video processing authorized")

    studio = CreatorStudio(db.sessions)
    note = await studio.save_note(principal_a, SaveNote(note="Temporal note A", language="en"))
    job = await studio.generate(principal_a, note["id"], Generate(command_id=uuid4(), version=1))
    client = await Client.connect(environ.get("TEST_TEMPORAL_ADDRESS", "127.0.0.1:57239"))
    queue = f"multi-account-synthetic-{uuid4()}"
    activities = StudioActivities(studio, Model())
    async with Worker(
        client,
        task_queue=queue,
        workflows=[CreatorStudioWorkflow],
        activities=[activities.execute, activities.fail],
    ):
        launcher = StudioLauncher(client, queue)
        identity = await launcher.start(StudioInput(job_id=job["id"]))
        assert await launcher.start(StudioInput(job_id=job["id"])) == identity
        await asyncio.wait_for(entered.wait(), 15)
        async with db.sessions.begin() as session:
            session.add(WorkspacePreference(user_id=actor.user_id, social_account_id=second_id))
        assert not (await studio.history(principal_b))["notes"]
        release.set()
        await asyncio.wait_for(client.get_workflow_handle(identity).result(), 15)
    assert len((await studio.detail(principal_a, note["id"]))["revisions"]) == 1
    assert not (await studio.history(principal_b))["notes"]
    history = await client.get_workflow_handle(identity).fetch_history()
    assert "Temporal note A" not in history.to_json()


async def test_0061_preserves_existing_owner_session_and_note(
    isolated_migration_db: MigrationDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alembic import command

    from test_media_analysis_artifacts_integration import alembic_config, migration_url

    db = isolated_migration_db
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0060")
    issued = await signup(db)
    old_principal = await authenticate(db, issued)
    account, note, content = uuid4(), uuid4(), uuid4()
    async with db.sessions.begin() as session:
        await session.execute(
            text("""INSERT INTO social_accounts
            (id,creator_id,platform,external_account_id,handle,raw_payload,fetched_at)
            VALUES (:id,:creator,'instagram','existing-resource','existing','{}',now())"""),
            {"id": account, "creator": old_principal.creator.id},
        )
        session.add(
            SocialConnection(
                creator_id=old_principal.creator.id,
                provider="instagram",
                social_account_id=account,
                provider_subject_id="existing-subject",
                provider_issuer="existing-app",
                status="active",
                granted_scopes=[],
            )
        )
        await session.execute(
            text("""INSERT INTO studio_notes (id,creator_id,note,language,version)
            VALUES (:id,:creator,'Existing note before 0061','ru',1)"""),
            {"id": note, "creator": old_principal.creator.id},
        )
        session.add(
            ContentItem(
                id=content,
                social_account_id=account,
                platform="instagram",
                external_content_id="existing-content",
                kind="short_video",
                caption="Existing publication",
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
        )
    with migration_url(db.url):
        command.upgrade(alembic_config(), "head")
    restored = await authenticate(db, issued)
    assert restored.principal.user.id == old_principal.principal.user.id
    assert restored.creator.id == old_principal.creator.id
    settings = get_settings().model_copy(update={"creator_studio_owner_id": issued.session.user_id})
    monkeypatch.setattr(
        "app.infrastructure.persistence.creator_studio.get_settings", lambda: settings
    )
    result = await CreatorStudio(db.sessions).detail(restored, note)
    assert result["note"] == "Existing note before 0061" and result["social_account_id"] == account
    async with db.sessions() as session:
        assert await resolve_account(session, restored) == account
        retained = await session.get(ContentItem, content)
        assert retained and retained.caption == "Existing publication"
        connection = await session.scalar(
            select(SocialConnection).where(SocialConnection.social_account_id == account)
        )
        assert connection and connection.provider_subject_id == "existing-subject"
