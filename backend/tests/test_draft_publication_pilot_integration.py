"""Safe production-proxy browser pilot, isolated DB; stop before publication confirmation."""

import asyncio
import json
import os
import shutil
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import uvicorn
from httpx import AsyncClient
from sqlalchemy import func, select

from app.api.routes.workspace import get_drafts, get_workspace
from app.config import Settings, get_settings
from app.creators.models import Creator
from app.creators.workspace import CreatorWorkspace, WorkspaceResults
from app.decision.decision import DecisionStatus
from app.identity.application import IdentityService
from app.identity.models import User
from app.infrastructure.database import get_session
from app.infrastructure.persistence.creator_decision_views import GetCreatorDecisionView
from app.infrastructure.persistence.creator_drafts import CreatorDrafts
from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.main import app
from app.planning.models import ContentBrief
from app.social.application.browser_connections import BrowserConnectionStatus, ConnectionActor
from test_decision_outcome_integration import (
    _api_session,  # pyright: ignore[reportPrivateUsage]
)
from test_decision_outcome_integration import (
    _seed as seed_decision,  # pyright: ignore[reportPrivateUsage]
)
from test_draft_publication_integration import imported
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db


@pytest.mark.integration
@pytest.mark.parametrize("creative", [False, True])
@pytest.mark.asyncio
async def test_safe_pilot_stops_before_real_publication_confirmation(
    isolated_migration_db: MigrationDatabase,
    creative: bool,
):
    if os.environ.get("RUN_REEL_BRIEF_PILOT" if creative else "RUN_DRAFT_PUBLICATION_PILOT") != "1":
        pytest.skip("explicit isolated browser pilot gate")
    db = isolated_migration_db
    creator, account, decision, _ = await seed_decision(db, DecisionStatus.GENERIC_IDEATION)
    drafts = CreatorDrafts(db.sessions)
    brief = await drafts.use(creator, account, decision)
    if not creative:
        await imported(db, account, timedelta(hours=1))
    else:
        from app.infrastructure.persistence.creator_drafts import SaveDraft

        for version in (1, 2):
            brief = await drafts.save(
                creator,
                account,
                brief.id,
                SaveDraft(
                    version=version,
                    concept="Explain a common process",
                    objective="Explain a common process",
                    hook="",
                    intended_content_format="Short video",
                ),
            )
    async with db.sessions.begin() as session:
        user = User()
        session.add(user)
        await session.flush()
        model = await session.get(Creator, creator)
        assert model
        model.owner_user_id = user.id
        model.preferred_language = "en"
        model.onboarding_completed_at = datetime.now(UTC)
        issued = await IdentityService(SqlAlchemyIdentityRepository(session)).issue_session(user.id)

    backend_socket = socket.socket()
    backend_socket.bind(("127.0.0.1", 0))
    backend_port = backend_socket.getsockname()[1]
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        web_port = reservation.getsockname()[1]
    origin = f"http://127.0.0.1:{web_port}"
    settings = Settings(_env_file=None, web_origin=origin, session_dev_cookie_enabled=True)  # pyright: ignore[reportCallIssue]

    class PilotWorkspace:
        async def execute(self, actor: ConnectionActor) -> CreatorWorkspace:
            assert actor.creator_id == creator
            view = await GetCreatorDecisionView(db.sessions).detail(
                decision, creator, account, datetime.now(UTC)
            )
            return CreatorWorkspace(
                state="ready_for_results",
                next_action="view_results",
                connection=BrowserConnectionStatus(
                    provider="instagram",
                    state="connected",
                    social_account_id=account,
                    display_name="Isolated synthetic pilot",
                    insights_access=True,
                ),
                results=WorkspaceResults(decision_available=True, decision=view),
            )

    from functools import partial

    app.dependency_overrides.update(
        {
            get_settings: lambda: settings,
            get_session: partial(_api_session, db),
            get_drafts: lambda: drafts,
            get_workspace: lambda: PilotWorkspace(),
        }
    )
    root = Path(__file__).resolve().parents[2] / "apps" / "web"
    node = shutil.which("node")
    assert node and (root / ".next" / "BUILD_ID").is_file()
    server = uvicorn.Server(
        uvicorn.Config(
            app, log_level="critical", access_log=False, lifespan="off", proxy_headers=False
        )
    )
    serving = asyncio.create_task(server.serve(sockets=[backend_socket]))
    web: asyncio.subprocess.Process | None = None
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started
        web = await asyncio.create_subprocess_exec(
            node,
            "node_modules/next/dist/bin/next",
            "start",
            "--hostname",
            "127.0.0.1",
            "--port",
            str(web_port),
            cwd=root,
            env=os.environ
            | {"NODE_ENV": "production", "DECISION_API_URL": f"http://127.0.0.1:{backend_port}"},
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        async with AsyncClient(base_url=origin) as client:
            for _ in range(100):
                try:
                    if (await client.get("/")).status_code == 200:
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.1)
            else:
                pytest.fail("pilot Next server failed to start")
        for language in ("en", "ru"):
            async with db.sessions.begin() as session:
                model = await session.get(Creator, creator)
                assert model
                model.preferred_language = language
            browser = await asyncio.create_subprocess_exec(
                node,
                "scripts/reel-brief-pilot.mjs"
                if creative
                else "scripts/draft-publication-pilot.mjs",
                cwd=root,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(
                    browser.communicate(
                        json.dumps(
                            {"origin": origin, "cookie": issued.secret, "language": language}
                        ).encode()
                    ),
                    45,
                )
                assert browser.returncode == 0, stderr.decode()
                evidence = json.loads(stdout)
                assert evidence["language"] == language
                assert evidence["desktop_mobile"] and evidence["publication_writes"] == 0
            finally:
                if browser.returncode is None:
                    browser.kill()
                    await browser.wait()
        async with db.sessions() as session:
            row = await session.get(ContentBrief, brief.id)
            assert (
                row
                and row.published_content_item_id is None
                and row.version == (5 if creative else 1)
            )
            assert row.source_decision_id == decision
            assert bool(row.creator_context) == creative and bool(row.production_plan) == creative
            assert await session.scalar(select(func.count()).select_from(OutboxEvent)) == 0
            from sqlalchemy import text

            assert await session.scalar(text("SELECT count(*) FROM decision_executions")) == 0
            assert (
                await session.scalar(text("SELECT count(*) FROM decision_trial_publications")) == 0
            )
    finally:
        if web:
            web.terminate()
            await web.wait()
        server.should_exit = True
        await serving
        app.dependency_overrides.clear()
