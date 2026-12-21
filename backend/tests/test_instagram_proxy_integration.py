"""Production Next proxy with real sessions, Redis and encrypted PostgreSQL credentials."""

import asyncio
import os
import shutil
import socket
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
import uvicorn
from fastapi import Request
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import Client
from temporalio.worker import Worker

from app.api.browser_connections import get_browser_connections, get_browser_persistence
from app.api.dependencies import get_canonical_read_service
from app.api.email_auth import get_email_auth
from app.api.recent_import import get_recent_import
from app.api.routes.onboarding import get_onboarding_command
from app.config import Settings, get_settings
from app.content.models import ContentItem, MetricSnapshot
from app.identity.email import EmailAuthentication
from app.identity.onboarding import CompleteOnboarding
from app.infrastructure.database import get_session
from app.infrastructure.email import CapturingEmailSender
from app.infrastructure.oauth_redis import RedisOAuthStateStore
from app.infrastructure.persistence.browser_connections import (
    SqlAlchemyBrowserConnectionPersistence,
)
from app.infrastructure.persistence.canonical_reads import SqlAlchemyCanonicalReadRepository
from app.infrastructure.persistence.identity import SqlAlchemyIdentityUnitOfWork
from app.infrastructure.persistence.recent_imports import SqlAlchemyRecentImportUnitOfWork
from app.infrastructure.platforms.instagram.mock_connection import MockInstagramConnectionProvider
from app.infrastructure.platforms.instagram.mock_content import MockInstagramContentProvider
from app.infrastructure.temporal import (
    TemporalContentPageSyncLauncher,
    TemporalRecentImportLauncher,
)
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.main import app
from app.social.application.browser_connections import BrowserSocialConnections
from app.social.application.connections import StartSocialConnection
from app.social.application.read import CanonicalReadService
from app.social.application.recent_import import RecentContentImport
from app.social.models import SocialAccount, SocialConnection
from app.workflows.outbox import ContentPageSyncOutboxDispatcher
from app.workflows.recent_import import RecentContentImportWorkflow
from app.workflows.recent_import_activities import RecentImportActivities
from test_email_auth_integration import EMAIL, POLICY, auth, counts, dispatch_mail, token
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("import_content", [False, True])
async def test_mock_instagram_through_production_next_and_real_session(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
    import_content: bool,
) -> None:
    if os.environ.get("RUN_REDIS_INTEGRATION") != "1":
        pytest.skip("requires explicitly enabled real Redis integration")
    db, mail = isolated_migration_db, CapturingEmailSender()
    web_root = Path(__file__).resolve().parents[2] / "apps" / "web"
    assert (web_root / ".next" / "BUILD_ID").is_file(), "Run frontend production build first"
    node = shutil.which("node")
    assert node is not None
    backend_socket = socket.socket()
    backend_socket.bind(("127.0.0.1", 0))
    backend_port = backend_socket.getsockname()[1]
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        web_port = reservation.getsockname()[1]
    origin = f"http://127.0.0.1:{web_port}"
    flow = auth(db, policy=replace(POLICY, web_origin=origin))
    settings = Settings(_env_file=None, web_origin=origin, session_dev_cookie_enabled=True)  # pyright: ignore[reportCallIssue]
    observed: list[str] = []
    redis = Redis.from_url("redis://localhost:6379/0", decode_responses=True)  # pyright: ignore[reportUnknownMemberType]
    states = RedisOAuthStateStore(redis, key_prefix=f"test:next-social:{uuid4()}:")
    provider = MockInstagramConnectionProvider(origin, "mock-account-proxy")
    vault = PostgresEncryptedTokenVault("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=", db.sessions)

    def import_service() -> RecentContentImport:
        return RecentContentImport(
            vault,
            MockInstagramContentProvider(),
            SqlAlchemyRecentImportUnitOfWork(db.sessions),
            basic_scope="instagram_business_basic",
            insights_scope="instagram_business_manage_insights",
        )

    app.dependency_overrides[get_recent_import] = import_service
    app.dependency_overrides[get_canonical_read_service] = lambda: CanonicalReadService(
        SqlAlchemyCanonicalReadRepository(db.sessions)
    )
    worker: Worker | None = None
    working: asyncio.Task[None] | None = None
    dispatcher: ContentPageSyncOutboxDispatcher | None = None
    if import_content:
        temporal = await Client.connect("localhost:7233")
        queue = f"stage16b-proxy-{uuid4()}"
        activities = RecentImportActivities(import_service)
        worker = Worker(
            temporal,
            task_queue=queue,
            workflows=[RecentContentImportWorkflow],
            activities=[activities.checkpoint, activities.page, activities.fail],
        )
        working = asyncio.create_task(worker.run())
        dispatcher = ContentPageSyncOutboxDispatcher(
            TemporalContentPageSyncLauncher(temporal),
            recent_import_launcher=TemporalRecentImportLauncher(temporal, queue),
            session_factory=db.sessions,
        )
    persistence = SqlAlchemyBrowserConnectionPersistence(
        vault,
        basic_scope="instagram_business_basic",
        insights_scope="instagram_business_manage_insights",
        sessions=db.sessions,
    )
    connections = BrowserSocialConnections(
        StartSocialConnection(provider, states, state_ttl=timedelta(minutes=5)),
        provider,
        provider,
        states,
        persistence,
        redirect_uri=origin + "/connect/instagram/callback",
        basic_scope="instagram_business_basic",
        insights_scope="instagram_business_manage_insights",
    )
    app.dependency_overrides[get_browser_connections] = lambda: connections
    app.dependency_overrides[get_browser_persistence] = lambda: persistence
    app.dependency_overrides[get_onboarding_command] = lambda: CompleteOnboarding(
        SqlAlchemyIdentityUnitOfWork(db.sessions)
    )
    monkeypatch.setattr("app.api.routes.social_connections.get_browser_provider", lambda: provider)

    def email_dependency(request: Request) -> EmailAuthentication:
        for name in ("forwarded", "x-forwarded-for", "x-real-ip", "x-forwarded-host"):
            assert name not in request.headers
        assert request.client is not None
        observed.append(request.client.host)
        return flow

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_email_auth] = email_dependency

    async def session_dependency() -> AsyncIterator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    app.dependency_overrides[get_session] = session_dependency
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            log_level="critical",
            access_log=False,
            lifespan="off",
            proxy_headers=False,
        )
    )
    serving = asyncio.create_task(server.serve(sockets=[backend_socket]))
    web: asyncio.subprocess.Process | None = None
    content: list[dict[str, object]] = []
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
            cwd=web_root,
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
                pytest.fail("Next production server did not start")
            headers = {
                "Origin": origin,
                "Content-Type": "application/json",
                "Forwarded": "for=198.51.100.1",
                "X-Forwarded-For": "198.51.100.1",
                "X-Real-IP": "198.51.100.1",
                "X-Forwarded-Host": "attacker.example",
            }
            assert (
                await client.post(
                    "/api/auth/email/start",
                    json={"email": EMAIL},
                    headers=headers,
                )
            ).status_code == 200
            await dispatch_mail(db, mail)
            proof = token(mail.messages[-1])
            response = await client.post(
                "/api/auth/email/complete",
                json={"token": proof},
                headers=headers,
            )
            assert (
                response.status_code == 204
                and "superapp_session_dev=" in response.headers["set-cookie"]
            )
            assert (await client.get("/api/auth/session")).status_code == 200
            assert await counts(db) == [1, 1, 1, 1, 0]
            bootstrap = (await client.get("/api/auth/session")).json()
            safe = headers | {"X-CSRF-Token": bootstrap["csrf_token"]}
            assert (
                await client.post(
                    "/api/auth/onboarding",
                    headers=safe,
                    json={"display_name": "Proxy Creator", "preferred_language": "en"},
                )
            ).status_code == 200
            root = "/api/instagram"
            assert (await client.get(root + "/status")).json()["state"] == "not_connected"
            assert (await client.post(root + "/start", headers=headers)).status_code == 403
            started = await client.post(root + "/start", headers=safe)
            assert started.status_code == 200
            state = parse_qs(urlsplit(str(started.json()["authorization_url"])).query)["state"][0]
            consent_page = await client.get(started.json()["authorization_url"])
            assert consent_page.status_code == 200
            consent = await client.post(root + "/mock/consent", headers=safe, json={"state": state})
            assert consent.status_code == 200
            callback = str(consent.json()["callback_url"])
            landed = await client.get(callback)
            assert landed.status_code == 200
            assert landed.headers["referrer-policy"] == "no-referrer"
            assert "no-store" in landed.headers["cache-control"]
            assert "frame-ancestors 'none'" in landed.headers["content-security-policy"]
            async with db.sessions() as session:
                assert await session.scalar(select(func.count()).select_from(SocialAccount)) == 0
            query = parse_qs(urlsplit(callback).query)
            completion = {"state": state, "code": query["code"][0]}
            connected = await client.post(root + "/complete", headers=safe, json=completion)
            assert connected.status_code == 200
            first = connected.json()
            assert first["state"] == "connected" and first["username"] == "silver_bullet_test"
            async with db.sessions() as session:
                persisted_connection = await session.get(SocialConnection, first["connection_id"])
                persisted_account = await session.get(SocialAccount, first["social_account_id"])
                assert persisted_connection and persisted_account
                assert persisted_connection.social_account_id == persisted_account.id
                assert (
                    persisted_connection.provider_subject_id
                    != persisted_account.external_account_id
                )
            for private in ("access_token", "secret_ref", completion["code"]):
                assert private not in connected.text
            assert (
                await client.post(root + "/complete", headers=safe, json=completion)
            ).status_code == 400
            client.headers["X-Social-Account-Id"] = first["social_account_id"]
            for _ in range(2):
                assert (await client.get(root + "/status")).json()["social_account_id"] == first[
                    "social_account_id"
                ]
            # Actual logout and fresh magic-link sign-in retain the same account.
            if import_content:
                assert dispatcher is not None
                import_root = root + f"/{first['social_account_id']}"
                assert (
                    await client.post(import_root + "/import", headers=headers)
                ).status_code == 403
                started_import = await client.post(import_root + "/import", headers=safe)
                assert started_import.status_code == 202
                repeated_start = await client.post(import_root + "/import", headers=safe)
                assert repeated_start.json()["import_id"] == started_import.json()["import_id"]
                assert await dispatcher.dispatch_once()
                imported: dict[str, object] = {}
                for _ in range(100):
                    imported = (await client.get(import_root + "/import-status")).json()
                    if imported["state"] != "importing":
                        break
                    await asyncio.sleep(0.05)
                assert imported["state"] == "completed" and imported["pages"] == 2, imported
                assert imported["imported"] == imported["queued_for_analysis"] == 4
                content = (await client.get(import_root + "/imported-content")).json()
                assert len(content) == 4
                assert (await client.get(import_root + "/import-status")).json() == imported
                async with db.sessions() as session:
                    assert all(
                        m.observed_at >= m.fetched_at - timedelta(seconds=1)
                        for m in (await session.scalars(select(MetricSnapshot))).all()
                    )
            assert (await client.post("/api/auth/logout", headers=safe)).status_code == 204
            assert (await client.get(root + "/status")).status_code == 401
            assert (
                await client.post("/api/auth/email/start", json={"email": EMAIL}, headers=headers)
            ).status_code == 200
            await dispatch_mail(db, mail)
            assert (
                await client.post(
                    "/api/auth/email/complete",
                    json={"token": token(mail.messages[-1])},
                    headers=headers,
                )
            ).status_code == 204
            new_session = (await client.get("/api/auth/session")).json()
            safe = headers | {"X-CSRF-Token": new_session["csrf_token"]}
            if import_content:
                assert dispatcher is not None
                import_root = root + f"/{first['social_account_id']}"
                assert len((await client.get(import_root + "/imported-content")).json()) == 4
                assert (await client.get(import_root + "/import-status")).json()[
                    "state"
                ] == "completed"
                assert (await client.post(import_root + "/import", headers=safe)).status_code == 202
                assert await dispatcher.dispatch_once()
                again_import: dict[str, object] = {}
                for _ in range(100):
                    again_import = (await client.get(import_root + "/import-status")).json()
                    if again_import["state"] != "importing":
                        break
                    await asyncio.sleep(0.05)
                assert again_import["state"] == "completed" and again_import["created"] == 0
                assert again_import["queued_for_analysis"] == 0
                assert {
                    item["id"]
                    for item in (await client.get(import_root + "/imported-content")).json()
                } == {item["id"] for item in content}
            assert (await client.get(root + "/status")).json()["social_account_id"] == first[
                "social_account_id"
            ]
            disconnected = await client.post(
                root + f"/{first['connection_id']}/disconnect", headers=safe
            )
            assert (
                disconnected.status_code == 200 and disconnected.json()["state"] == "disconnected"
            )
            again = await client.post(root + "/start", headers=safe)
            state = parse_qs(urlsplit(str(again.json()["authorization_url"])).query)["state"][0]
            consent = await client.post(root + "/mock/consent", headers=safe, json={"state": state})
            query = parse_qs(urlsplit(str(consent.json()["callback_url"])).query)
            final = await client.post(
                root + "/complete", headers=safe, json={"state": state, "code": query["code"][0]}
            )
            assert (
                final.status_code == 200
                and final.json()["social_account_id"] == first["social_account_id"]
            )
            assert final.json()["authorization_generation"] == 3
            async with db.sessions() as session:
                assert await session.scalar(select(func.count()).select_from(SocialAccount)) == 1
                assert await session.scalar(select(func.count()).select_from(ContentItem)) == (
                    4 if import_content else 0
                )
                if not import_content:
                    assert (
                        await session.scalar(select(func.count()).select_from(MetricSnapshot)) == 0
                    )
            for invalid in ("sync", "callback", "../../auth/session"):
                assert (await client.get(root + "/" + invalid)).status_code in {400, 404}
            assert set(observed) == {"127.0.0.1"}
            assert (await client.get("/dev/operator")).status_code == 404
    finally:
        if worker is not None:
            await worker.shutdown()
        if working is not None:
            await working
        if web is not None and web.returncode is None:
            web.terminate()
            await asyncio.wait_for(web.wait(), timeout=10)
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=10)
        backend_socket.close()
        app.dependency_overrides.clear()
        await states.close()
