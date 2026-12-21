"""Real Next production → Uvicorn → PostgreSQL browser-principal lifecycle."""

import asyncio
import json
import os
import shutil
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
import uvicorn
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.browser_connections import (
    get_browser_connections,
    get_browser_persistence,
    get_browser_provider,
)
from app.api.email_auth import get_email_auth
from app.api.recent_import import get_recent_import
from app.api.routes.decisions import get_view_service
from app.api.routes.onboarding import get_onboarding_command
from app.api.routes.workspace import get_analysis_retry, get_workspace
from app.config import Settings, get_settings
from app.content.analysis_retry import RetryCurrentContentAnalysis
from app.decision.context import RoutingStatus
from app.decision.decision import DecisionStatus
from app.decision.generate import output_bytes
from app.decision.wire import model_context_json
from app.dev.workspace_fixture import transition_fixture
from app.identity.onboarding import CompleteOnboarding
from app.infrastructure.database import get_session
from app.infrastructure.email import CapturingEmailSender
from app.infrastructure.oauth_local import InMemoryOAuthStateStore
from app.infrastructure.persistence.analysis_retry import SqlAlchemyAnalysisRetry
from app.infrastructure.persistence.browser_connections import (
    SqlAlchemyBrowserConnectionPersistence,
)
from app.infrastructure.persistence.creator_decision_views import GetCreatorDecisionView
from app.infrastructure.persistence.creator_workspace import GetCreatorWorkspace
from app.infrastructure.persistence.decisions import DecisionRow
from app.infrastructure.persistence.identity import SqlAlchemyIdentityUnitOfWork
from app.infrastructure.persistence.recent_imports import SqlAlchemyRecentImportUnitOfWork
from app.infrastructure.platforms.instagram.mock_connection import MockInstagramConnectionProvider
from app.infrastructure.platforms.instagram.mock_content import MockInstagramContentProvider
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.main import app
from app.social.application.browser_connections import BrowserSocialConnections
from app.social.application.connections import StartSocialConnection
from app.social.application.recent_import import RecentContentImport
from test_browser_connections_integration import BASIC, INSIGHTS
from test_creator_workspace_integration import mock_mode as mock_mode
from test_decision_v1 import context, output
from test_email_auth_integration import EMAIL, POLICY, VAULT_KEY, auth, dispatch_mail, token
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_recent_import_integration import finish

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize(
    "reconciled_timeout,recovery,concurrent_retry,automatic_refresh",
    [
        (False, False, False, False),
        (True, False, False, False),
        (False, True, False, False),
        (False, True, True, False),
        (False, False, False, True),
    ],
    ids=["normal", "timeout", "retry", "concurrent-retry", "automatic-decision"],
)
async def test_persisted_workspace_through_production_proxy(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
    reconciled_timeout: bool,
    recovery: bool,
    concurrent_retry: bool,
    automatic_refresh: bool,
) -> None:
    if (reconciled_timeout or recovery) and os.environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires local Temporal for production-proxy timeout journey")
    db, mail = isolated_migration_db, CapturingEmailSender()
    # A clean build may live outside the source checkout. Never depend on a stale
    # integration .next tree; CI/operator supplies the reviewed build root.
    web_root = Path(
        os.environ.get(
            "WORKSPACE_PRODUCTION_WEB_ROOT",
            str(Path(__file__).resolve().parents[2] / "apps" / "web"),
        )
    ).resolve()
    assert (web_root / ".next" / "BUILD_ID").is_file(), "Run frontend production build first"
    node = shutil.which("node")
    assert node
    backend_socket = socket.socket()
    backend_socket.bind(("127.0.0.1", 0))
    backend_port = backend_socket.getsockname()[1]
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        web_port = reservation.getsockname()[1]
    origin = f"http://127.0.0.1:{web_port}"
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        web_origin=origin,
        session_dev_cookie_enabled=True,
        instagram_redirect_uri=origin + "/connect/instagram/callback",
    )
    # Four independent sign-ins in the recovery journey fit this test's window.
    # Production limits and authentication enforcement are unchanged.
    flow = auth(db, policy=replace(POLICY, web_origin=origin, email_limit=4 if recovery else 3))
    vault = PostgresEncryptedTokenVault(VAULT_KEY, db.sessions)
    provider = MockInstagramConnectionProvider(origin, "mock-workspace-fixture")
    monkeypatch.setattr("app.api.routes.social_connections.get_browser_provider", lambda: provider)
    states = InMemoryOAuthStateStore()
    persistence = SqlAlchemyBrowserConnectionPersistence(
        vault, basic_scope=BASIC, insights_scope=INSIGHTS, sessions=db.sessions
    )
    connections = BrowserSocialConnections(
        StartSocialConnection(provider, states, state_ttl=timedelta(minutes=5)),
        provider,
        provider,
        states,
        persistence,
        redirect_uri=origin + "/connect/instagram/callback",
        basic_scope=BASIC,
        insights_scope=INSIGHTS,
    )

    class AutomaticEvidenceMock(MockInstagramContentProvider):
        async def list_content_page(
            self,
            access_token: str,
            provider_account_id: str,
            *,
            cursor: str | None,
            page_size: int | None,
        ):
            from decimal import Decimal

            from app.social.application.content_listing_dtos import ContentPage, ProviderContentItem
            from app.social.application.metrics_dtos import ProviderMetricObservation

            page = await super().list_content_page(
                access_token, provider_account_id, cursor=None, page_size=5
            )
            base = page.items[0]
            start = int(cursor) if cursor else 0
            size = page_size or 5
            items: list[ProviderContentItem] = []
            for index in range(start, min(start + size, 8)):
                publication = datetime(2026, 9, 29, 9, tzinfo=UTC) - timedelta(days=index)
                identity = f"mock-media-{provider_account_id}-automatic-{index}"
                items.append(
                    replace(
                        base,
                        provider_content_id=identity,
                        published_at=publication,
                        media_url=f"https://media.example.invalid/{identity}.mp4",
                        raw_payload={"synthetic": "automatic-evidence", "index": index},
                        current_metrics=(
                            ProviderMetricObservation(
                                metric_name="views",
                                metric_value=Decimal(120 + index),
                                observed_at=publication + timedelta(hours=24),
                            ),
                        ),
                    )
                )
            return ContentPage(
                items=tuple(items), next_cursor=str(start + size) if start + size < 8 else None
            )

    imported_total = 8 if automatic_refresh else 4

    def importer() -> RecentContentImport:
        return RecentContentImport(
            vault,
            AutomaticEvidenceMock() if automatic_refresh else MockInstagramContentProvider(),
            SqlAlchemyRecentImportUnitOfWork(db.sessions),
            basic_scope=BASIC,
            insights_scope=INSIGHTS,
        )

    async def session_dependency() -> AsyncIterator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    app.dependency_overrides.update(
        {
            get_settings: lambda: settings,
            get_email_auth: lambda: flow,
            get_session: session_dependency,
            get_onboarding_command: lambda: CompleteOnboarding(
                SqlAlchemyIdentityUnitOfWork(db.sessions)
            ),
            get_browser_provider: lambda: provider,
            get_browser_persistence: lambda: persistence,
            get_browser_connections: lambda: connections,
            get_recent_import: importer,
            get_analysis_retry: lambda: RetryCurrentContentAnalysis(
                SqlAlchemyAnalysisRetry(db.sessions)
            ),
            get_workspace: lambda: GetCreatorWorkspace(
                basic_scope=BASIC, insights_scope=INSIGHTS, sessions=db.sessions
            ),
            get_view_service: lambda: GetCreatorDecisionView(db.sessions),
        }
    )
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
            if serving.done():
                await serving
                pytest.fail("Backend exited before readiness")
            await asyncio.sleep(0.05)
        assert server.started
        standalone = web_root / "server.js"
        entrypoint = (
            (str(standalone),)
            if standalone.is_file()
            else (
                "node_modules/next/dist/bin/next", "start", "--hostname", "127.0.0.1",
                "--port", str(web_port),
            )
        )
        web = await asyncio.create_subprocess_exec(
            node,
            *entrypoint,
            cwd=web_root,
            env=os.environ
            | {
                "NODE_ENV": "production", "DECISION_API_URL": f"http://127.0.0.1:{backend_port}",
                "HOSTNAME": "127.0.0.1", "PORT": str(web_port),
            },
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        async with AsyncClient(base_url=origin) as client:
            for _ in range(100):
                assert web.returncode is None, "Next exited before readiness"
                if serving.done():
                    await serving
                    pytest.fail("Backend exited during Next readiness")
                try:
                    if (await client.get("/")).status_code == 200:
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.1)
            else:
                pytest.fail("Next production server did not start")
            assert (await client.get("/api/workspace/status")).status_code == 401

            async def login(browser_client: AsyncClient = client) -> dict[str, str]:
                assert (
                    await browser_client.post(
                        "/api/auth/email/start",
                        json={"email": EMAIL, "language": "en"},
                        headers={"Origin": origin},
                    )
                ).status_code == 200
                await dispatch_mail(db, mail)
                assert (
                    await browser_client.post(
                        "/api/auth/email/complete",
                        json={"token": token(mail.messages[-1])},
                        headers={"Origin": origin},
                    )
                ).status_code == 204
                bootstrap = (await browser_client.get("/api/auth/session")).json()
                return {"Origin": origin, "X-CSRF-Token": bootstrap["csrf_token"]}

            headers = await login()
            principal = (await client.get("/api/auth/session")).json()
            assert (
                await client.post(
                    "/api/auth/onboarding",
                    json={"display_name": "Workspace fixture", "preferred_language": "en"},
                    headers=headers,
                )
            ).status_code == 200

            async def status() -> dict[str, Any]:
                response = await client.get("/api/workspace/status")
                assert (
                    response.status_code == 200
                    and response.headers["cache-control"] == "private, no-store"
                )
                return response.json()

            async def visual(state: str, screenshot_tag: str | None = None) -> None:
                if not os.environ.get("WORKSPACE_PLAYWRIGHT_MODULE"):
                    return
                review = await asyncio.create_subprocess_exec(
                    node,
                    "scripts/workspace-visual.mjs",
                    cwd=web_root,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                payload = {
                    "origin": origin,
                    "cookie": client.cookies.get("superapp_session_dev"),
                    "state": state,
                    "screenshotTag": screenshot_tag or state,
                    "screenshotDir": os.environ.get(
                        "WORKSPACE_SCREENSHOT_DIR", "/private/tmp/stage16c-ux"
                    ),
                }
                stdout, stderr = await asyncio.wait_for(
                    review.communicate(json.dumps(payload).encode()), 60
                )
                assert review.returncode == 0, stderr.decode()
                assert json.loads(stdout)["responsive"]

            assert (await status())["state"] == "no_instagram"
            await visual("no_instagram")
            started = (await client.post("/api/instagram/start", headers=headers)).json()
            state = parse_qs(urlsplit(str(started["authorization_url"])).query)["state"][0]
            consent = (
                await client.post(
                    "/api/instagram/mock/consent", json={"state": state}, headers=headers
                )
            ).json()
            callback = parse_qs(urlsplit(str(consent["callback_url"])).query)
            connected = await client.post(
                "/api/instagram/complete",
                json={"state": state, "code": callback["code"][0]},
                headers=headers,
            )
            assert connected.status_code == 200
            account = UUID(connected.json()["social_account_id"])
            assert (await status())["state"] == "connected_no_import"
            await visual("connected_no_import")
            started_import = await client.post(f"/api/instagram/{account}/import", headers=headers)
            assert started_import.status_code == 202
            assert (await status())["state"] == "importing"
            await visual("importing")
            await finish(importer(), UUID(started_import.json()["import_id"]))
            assert (await status())["analysis"]["queued_count"] == imported_total
            await visual("analysis_queued")
            if reconciled_timeout:
                from sqlalchemy import func, select, update

                from app.content.models import ContentMediaAsset
                from app.infrastructure.persistence.analysis_execution import AnalysisExecution
                from app.infrastructure.persistence.analysis_reconciliation import (
                    AnalysisExecutionReconciler,
                )
                from app.infrastructure.persistence.runtime_state import OutboxEvent
                from test_analysis_reconciliation_integration import age
                from test_analysis_reconciliation_temporal_integration import timed_out_execution

                async with db.sessions.begin() as session:
                    asset_id = await session.scalar(select(ContentMediaAsset.id).limit(1))
                    await session.execute(
                        update(OutboxEvent).values(dispatched_at=func.clock_timestamp())
                    )
                assert asset_id
                temporal = await timed_out_execution(db, asset_id)
                assert (await status())["state"] == "analyzing"
                await age(db)
                assert await AnalysisExecutionReconciler(temporal, db.sessions).reconcile() == 1
                terminal = await status()
                assert terminal["analysis"]["running_count"] == 0
                assert terminal["analysis"]["failed_count"] == 1
                assert terminal["poll_after_seconds"] is None
                assert terminal["state"] != "analyzing"
                async with db.sessions() as session:
                    observation = await session.scalar(select(AnalysisExecution))
                    assert observation
                    checked, finished = observation.checked_at, observation.finished_at
                assert await status() == terminal  # Refresh is read-only.
                assert (await client.post("/api/auth/logout", headers=headers)).status_code == 204
                headers = await login()
                assert await status() == terminal
                async with db.sessions() as session:
                    observation = await session.scalar(select(AnalysisExecution))
                    assert observation and (observation.checked_at, observation.finished_at) == (
                        checked,
                        finished,
                    )
            await transition_fixture(account, "running", sessions=db.sessions)
            assert (await status())["state"] == "analyzing"
            await visual("analyzing")
            await transition_fixture(account, "running", completed=2, sessions=db.sessions)
            assert (await status())["analysis"]["completed_count"] == 2
            await visual("partially_analyzed")
            # Refresh is a new GET and shows durable state, with no writes.
            assert (await status())["analysis"]["completed_count"] == 2
            await transition_fixture(account, "failed", completed=3, sessions=db.sessions)
            failed = await status()
            assert (
                failed["analysis"]["completed_count"] == 3
                and failed["analysis"]["failed_count"] == imported_total - 3
            )
            await visual("partially_analyzed", "analysis_failure")
            if recovery:
                from sqlalchemy import func, select, update

                from app.content.models import ContentMediaAsset
                from app.infrastructure.persistence.analysis_execution import AnalysisExecution
                from app.infrastructure.persistence.runtime_state import OutboxEvent
                from retry_pipeline_fixture import recovery_workers

                target = next(i for i in failed["content"] if i["analysis_state"] == "failed")
                async with db.sessions.begin() as session:
                    asset_id = await session.scalar(
                        select(ContentMediaAsset.id).where(
                            ContentMediaAsset.content_item_id == UUID(target["content_id"])
                        )
                    )
                    assert asset_id
                    await session.execute(
                        update(OutboxEvent).values(dispatched_at=func.clock_timestamp())
                    )
                    # Controlled failure setup only; all subsequent writes come from
                    # retry/outbox/acquisition/measurement/automatic assembly.
                    await session.execute(
                        update(AnalysisExecution)
                        .where(
                            AnalysisExecution.asset_id == asset_id,
                            AnalysisExecution.state == "failed",
                        )
                        .values(failure_category="transient")
                    )
                target = next(
                    i
                    for i in (await status())["content"]
                    if i["content_id"] == target["content_id"]
                )
                assert target["retry_available"]
                retry_url = "/api/workspace/content/" + target["content_id"] + "/retry-analysis"
                retry_headers = headers | {
                    "X-Social-Account-Id": str(account),
                    "If-Match": target["source_token"],
                }
                assert (await client.get(retry_url, headers=retry_headers)).status_code == 404
                assert (
                    await client.post(
                        retry_url, headers=retry_headers | {"Origin": "https://foreign.test"}
                    )
                ).status_code == 403
                assert (
                    await client.post(retry_url, headers=retry_headers | {"X-CSRF-Token": "0" * 64})
                ).status_code == 403
                foreign = "/api/workspace/content/" + str(uuid4()) + "/retry-analysis"
                assert (await client.post(foreign, headers=retry_headers)).status_code == 404
                assert (
                    await client.post(retry_url, headers=retry_headers | {"If-Match": "0" * 64})
                ).json()["outcome"] == "STALE"
                if concurrent_retry:
                    responses = await asyncio.gather(
                        *(client.post(retry_url, headers=retry_headers) for _ in range(6))
                    )
                    assert all(response.status_code == 200 for response in responses)
                    outcomes = [response.json()["outcome"] for response in responses]
                    assert outcomes.count("STARTED") == 1
                    assert outcomes.count("ALREADY_IN_PROGRESS") == 5
                elif os.environ.get("WORKSPACE_PLAYWRIGHT_MODULE"):
                    browser_retry = await asyncio.create_subprocess_exec(
                        node,
                        "scripts/workspace-retry-visual.mjs",
                        cwd=web_root,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    stdout, stderr = await asyncio.wait_for(
                        browser_retry.communicate(
                            json.dumps(
                                {
                                    "origin": origin,
                                    "cookie": client.cookies.get("superapp_session_dev"),
                                }
                            ).encode()
                        ),
                        60,
                    )
                    assert browser_retry.returncode == 0, stderr.decode()
                    assert json.loads(stdout)["outcome"] == "STARTED"
                else:
                    assert (await client.post(retry_url, headers=retry_headers)).json()[
                        "outcome"
                    ] == "STARTED"
                assert (await client.post(retry_url, headers=retry_headers)).json()[
                    "outcome"
                ] == "ALREADY_IN_PROGRESS"
                async with AsyncClient(base_url=origin) as second:
                    second_headers = await login(second)
                    assert (
                        await second.post(
                            retry_url,
                            headers=second_headers
                            | {
                                "X-Social-Account-Id": str(account),
                                "If-Match": target["source_token"],
                            },
                        )
                    ).json()["outcome"] == "ALREADY_IN_PROGRESS"
                assert (await status())["analysis"]["queued_count"] == 1
                async with recovery_workers(db, asset_id) as (dispatcher, entered, release, _):
                    assert await dispatcher.dispatch_once()
                    await asyncio.wait_for(entered.wait(), 20)
                    assert (await status())["analysis"]["running_count"] == 1
                    release.set()
                    async with asyncio.timeout(30):
                        while (await status())["analysis"]["completed_count"] != 4:
                            await dispatcher.dispatch_once()
                            await asyncio.sleep(0.05)
                complete_retry = await status()
                assert complete_retry["state"] == "analysis_complete"
                assert complete_retry["results"]["decision"] is None
                assert await status() == complete_retry
                refreshed = next(
                    i for i in complete_retry["content"] if i["content_id"] == target["content_id"]
                )
                retry_headers["If-Match"] = refreshed["source_token"]
                assert (await client.post(retry_url, headers=retry_headers)).json()[
                    "outcome"
                ] == "ALREADY_COMPLETE"
                assert (await client.post("/api/auth/logout", headers=headers)).status_code == 204
                assert (await client.post(retry_url, headers=retry_headers)).status_code == 401
                headers = await login()
                assert await status() == complete_retry
            else:
                assert all(not i["retry_available"] for i in failed["content"])
            await transition_fixture(account, "completed", sessions=db.sessions)
            completed = await status()
            assert (
                completed["state"] == "analysis_complete"
                and completed["results"]["decision"] is None
            )
            await visual("analysis_complete")
            verify_accept: Callable[[dict[str, Any]], Awaitable[None]] | None = None
            if automatic_refresh:
                from sqlalchemy import select

                from test_decision_refresh_integration import (
                    DeterministicProvider,
                    refresh_dispatcher,
                )

                automatic_provider = DeterministicProvider(db)
                automatic = refresh_dispatcher(db, automatic_provider)
                assert await automatic.dispatch_once()
                # Identical prepared evidence does not rewrite or invalidate the claim.
                assert not await automatic.dispatch_once()
                assert not await automatic.dispatch_once()
                assert automatic_provider.calls == 1
                async with db.sessions() as session:
                    persisted = await session.scalar(select(DecisionRow))
                    assert persisted and persisted.status == "weak_evidence_experiment"
                    decision_id = persisted.decision_id
                assert (await status())["results"]["decision_preparing"] is False
                # Instrument three actual Next -> Uvicorn -> PostgreSQL reads.
                from sqlalchemy import event

                from app.decision.context import DecisionContextV1
                from app.infrastructure.persistence.comparable_performance import (
                    BuildComparablePerformanceEvidence,
                )
                from app.infrastructure.persistence.content_performance_associations import (
                    BuildContentPerformanceAssociation,
                )
                from app.infrastructure.persistence.decision_context import (
                    SqlAlchemyDecisionContextReadRepository,
                )

                statements: list[str] = []

                def record(_conn: Any, _cursor: Any, statement: str, *_args: Any):
                    statements.append(statement)

                def forbidden(*_args: Any, **_kwargs: Any):
                    pytest.fail("production workspace GET reached a builder/provider/scheduler")

                with monkeypatch.context() as guard:
                    guard.setattr(
                        SqlAlchemyDecisionContextReadRepository, "read_context", forbidden
                    )
                    guard.setattr(
                        SqlAlchemyDecisionContextReadRepository, "select_inputs", forbidden
                    )
                    guard.setattr(DecisionContextV1, "__init__", forbidden)
                    guard.setattr(BuildComparablePerformanceEvidence, "execute", forbidden)
                    guard.setattr(BuildContentPerformanceAssociation, "execute", forbidden)
                    guard.setattr(automatic_provider, "generate", forbidden)
                    guard.setattr(
                        "app.infrastructure.persistence.decision_refresh.ensure_account_decision_refresh",
                        forbidden,
                    )
                    event.listen(db.engine.sync_engine, "before_cursor_execute", record)
                    try:
                        for _ in range(3):
                            assert (await status())["results"]["decision"]["decision_id"] == str(
                                decision_id
                            )
                    finally:
                        event.remove(db.engine.sync_engine, "before_cursor_execute", record)
                assert all(sql.lstrip().startswith(("SELECT", "WITH")) for sql in statements)
                assert automatic_provider.calls == 1
                # Saturate the real Stage 12A selection, then exercise omitted and
                # displacing future evidence through the production workspace proxy.
                from app.analytics.comparable_measurements import ComparableRawMetric
                from app.content.models import ContentItem
                from app.decision.refresh import DECISION_REFRESH_REQUESTED
                from app.infrastructure.persistence.runtime_state import OutboxEvent
                from test_decision_refresh_integration import metric

                async with db.sessions() as session:
                    identities = tuple(
                        (
                            await session.scalars(
                                select(ContentItem.id)
                                .where(ContentItem.social_account_id == account)
                                .order_by(ContentItem.published_at.desc(), ContentItem.id)
                            )
                        ).all()
                    )
                target = identities[0]
                for identity in identities:
                    for name in ComparableRawMetric:
                        if name == ComparableRawMetric.VIEWS:
                            continue  # exact imported 24h observation already exists
                        if identity == target and name == ComparableRawMetric.WATCH_TIME_AVERAGE_MS:
                            continue
                        await metric(db, identity, 50, name=name.value)
                    if identity != target:
                        await metric(db, identity, 55, name="comments", horizon_hours=72)
                while await automatic.dispatch_once():
                    pass
                assert len(automatic_provider.contexts[-1].performance_evidence) == 10
                stable = (await status())["results"]["decision"]["decision_id"]
                calls = automatic_provider.calls
                async with db.sessions() as session:
                    intent = await session.scalar(
                        select(OutboxEvent).where(
                            OutboxEvent.event_type == DECISION_REFRESH_REQUESTED
                        )
                    )
                    assert intent
                    unchanged = (
                        intent.available_at,
                        intent.dispatched_at,
                        intent.claim_token,
                        intent.payload,
                    )
                await metric(
                    db, target, 50, name="watch_time_average_ms", future=True, future_seconds=1
                )
                await asyncio.sleep(1.1)
                assert (await status())["results"]["decision"]["decision_id"] == stable
                assert (await status())["results"]["decision_preparing"] is False
                async with db.sessions() as session:
                    intent = await session.scalar(
                        select(OutboxEvent).where(
                            OutboxEvent.event_type == DECISION_REFRESH_REQUESTED
                        )
                    )
                    assert intent
                    assert (
                        intent.available_at,
                        intent.dispatched_at,
                        intent.claim_token,
                        intent.payload,
                    ) == unchanged
                assert not await automatic.dispatch_once()
                await metric(
                    db,
                    target,
                    60,
                    name="comments",
                    horizon_hours=72,
                    future=True,
                    future_seconds=30,
                )
                while await automatic.dispatch_once():
                    pass
                async with db.sessions() as session:
                    intent = await session.scalar(
                        select(OutboxEvent).where(
                            OutboxEvent.event_type == DECISION_REFRESH_REQUESTED
                        )
                    )
                    assert intent and intent.dispatched_at is None
                    assert intent.last_error == "scheduled:availability"
                assert automatic_provider.calls == calls
                assert (await status())["results"]["decision_preparing"] is False
                await asyncio.sleep(
                    max(0, (intent.available_at - datetime.now(UTC)).total_seconds()) + 0.1
                )
                assert (await status())["results"]["decision_preparing"] is True
                restarted = refresh_dispatcher(db, automatic_provider)
                while await restarted.dispatch_once():
                    pass
                assert automatic_provider.calls == calls + 1
                decision_id = UUID((await status())["results"]["decision"]["decision_id"])
                assert str(decision_id) != stable
                assert (await status())["results"]["decision_preparing"] is False

                async def verify_accepted_refresh(accepted: dict[str, Any]) -> None:
                    assert accepted["execution_id"] and accepted["trials"]
                    provider_calls = automatic_provider.calls
                    await metric(db, target, value=777, name="likes", offset_minutes=28)
                    # This later, dominated observation preserves the existing
                    # no-wakeup policy while the accepted experiment stays current.
                    assert not await automatic.dispatch_once()
                    retained = (await status())["results"]["decision"]
                    assert retained["decision_id"] == str(decision_id)
                    assert retained["execution_id"] == accepted["execution_id"]
                    assert retained["trials"] == accepted["trials"]
                    assert automatic_provider.calls == provider_calls

                verify_accept = verify_accepted_refresh
            else:
                # Explicit Stage 12 fixture, separate from analysis/import completion.
                ctx = context(
                    RoutingStatus.WEAK_EVIDENCE_EXPERIMENT,
                    creator_id=UUID(principal["creator_id"]),
                    account_id=account,
                )
                result = output(ctx, DecisionStatus.WEAK_EVIDENCE_EXPERIMENT)
                decision_id = uuid4()
                async with db.sessions.begin() as session:
                    session.add(
                        DecisionRow(
                            decision_id=decision_id,
                            creator_id=UUID(principal["creator_id"]),
                            social_account_id=account,
                            context_fingerprint=ctx.context_fingerprint,
                            decision_schema_version=1,
                            status=result.status.value,
                            context_json=ctx.canonical_json().decode(),
                            model_context_json=model_context_json(ctx),
                            output_json=output_bytes(result).decode(),
                            producer_json="{}",
                            generated_at=datetime.now(UTC),
                            attempt_count=1,
                        )
                    )
            assert (await status())["state"] == "ready_for_results"
            await visual("ready_for_results")
            action_headers = headers | {"X-Social-Account-Id": str(account)}
            accepted_response = await client.post(
                f"/api/workspace/decisions/{decision_id}/accept", headers=action_headers
            )
            assert accepted_response.status_code == 200, accepted_response.text
            if verify_accept is not None:
                await verify_accept(accepted_response.json())
            assert (await client.post("/api/auth/logout", headers=headers)).status_code == 204
            assert (await client.get("/api/workspace/status")).status_code == 401
            headers = await login()
            assert (await status())["analysis"]["completed_count"] == imported_total
            assert (await status())["results"]["decision"]["disposition"] == "accepted"
            # Current canonical connection failure is separate from downstream failure.
            from sqlalchemy import update

            from app.social.models import SocialConnection, SocialConnectionStatus

            async with db.sessions.begin() as session:
                await session.execute(
                    update(SocialConnection)
                    .where(SocialConnection.social_account_id == account)
                    .values(status=SocialConnectionStatus.ERROR)
                )
            assert (await status())["state"] == "connection_error"
            await visual("connection_error")
    finally:
        if web is not None and web.returncode is None:
            web.terminate()
            await asyncio.wait_for(web.wait(), 10)
        server.should_exit = True
        await asyncio.wait_for(serving, 10)
        backend_socket.close()
        app.dependency_overrides.clear()
