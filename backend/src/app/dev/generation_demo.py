"""Opt-in disposable Generation UI. No dotenv, provider routes or media workers."""

import asyncio
import json
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import uvicorn
from alembic import command
from alembic.config import Config
from fastapi import FastAPI, Request
from sqlalchemy import select, update
from sqlalchemy.engine import make_url
from starlette.responses import JSONResponse, RedirectResponse, Response
from temporalio.client import Client
from temporalio.worker import Worker

from app.config import Settings, get_settings

Settings.model_config["env_file"] = None
REVIEW = os.environ.get("SB_PERSONALIZATION_REVIEW") == "1"
PG_PORT, TEMPORAL_PORT, API_PORT, WEB_PORT = (
    (58461, 58462, 18161, 13161) if REVIEW else (58435, 58436, 18121, 13121)
)
REVIEW_PG_ROOT = (
    Path(os.environ["SB_REVIEW_PG_ROOT"]).resolve()
    if REVIEW and os.environ.get("SB_REVIEW_PG_ROOT")
    else None
)
DATABASE_PORT = 58435 if REVIEW_PG_ROOT else PG_PORT

from app.api.routes import account_center, auth_sessions, creator_studio, onboarding  # noqa: E402
from app.api.session_auth import set_session_cookie  # noqa: E402
from app.content.models import ContentItem  # noqa: E402
from app.creators.models import Creator  # noqa: E402
from app.identity.application import CompleteVerifiedSignup, IdentityService  # noqa: E402
from app.infrastructure.database import SessionLocal, engine  # noqa: E402
from app.infrastructure.persistence.creator_studio import CreatorStudio  # noqa: E402
from app.infrastructure.persistence.identity import (  # noqa: E402
    SqlAlchemyIdentityRepository,
    SqlAlchemyIdentityUnitOfWork,
)
from app.infrastructure.persistence.studio_models import ReelProfileRow, StudioJob  # noqa: E402
from app.social.models import SocialAccount, SocialConnection  # noqa: E402
from app.workflows.creator_studio import CreatorStudioWorkflow, StudioInput  # noqa: E402
from app.workflows.creator_studio_activities import StudioActivities, StudioLauncher  # noqa: E402


def guard() -> Path:
    directory = Path(os.environ.get("SB_DEMO_ROOT", "")).resolve()
    url = make_url(get_settings().database_url)
    if (
        os.environ.get("SB_SYNTHETIC_DEMO") != "1"
        or not directory.is_relative_to(Path("/tmp").resolve())
        or not directory.name.startswith("sb-generation-demo-")
        or (directory / "synthetic-only").read_text() != "generation-demo-v1\n"
        or url.host != "127.0.0.1"
        or url.port != DATABASE_PORT
        or url.username != "sb_demo"
        or url.database
        != (
            "generation_personalization_" + directory.name.split("-")[-1].lower()
            if REVIEW_PG_ROOT
            else "generation_demo_disposable"
        )
        or (
            REVIEW_PG_ROOT is not None
            and (
                not REVIEW_PG_ROOT.is_relative_to(Path("/tmp").resolve())
                or not REVIEW_PG_ROOT.name.startswith("sb-generation-demo-")
                or (REVIEW_PG_ROOT / "synthetic-only").read_text() != "generation-demo-v1\n"
            )
        )
        or get_settings().temporal_target != f"127.0.0.1:{TEMPORAL_PORT}"
        or get_settings().instagram_integration_mode != "disabled"
        or get_settings().creator_processing_enabled
        or get_settings().read_only_enabled
    ):
        raise RuntimeError("Требуется отдельное disposable окружение synthetic demo")
    return directory


async def main(directory: Path) -> None:
    resume = REVIEW and os.environ.get("SB_REVIEW_RESUME") == "1"
    if resume:
        from app.identity.contracts import IssuedSession

        receipt = json.loads((directory / "session.json").read_text())
        account = UUID(receipt["account"])
        async with SessionLocal() as session:
            principal = await IdentityService(
                SqlAlchemyIdentityRepository(session)
            ).authenticate_session(receipt["secret"])
        issued = IssuedSession(principal.principal.session, receipt["secret"])
    else:
        issued = await CompleteVerifiedSignup(SqlAlchemyIdentityUnitOfWork()).execute(
            f"synthetic-{uuid4().hex}@example.invalid", "Синтетический автор"
        )
        account = uuid4()
        async with SessionLocal.begin() as session:
            await session.execute(
                update(Creator)
                .where(Creator.owner_user_id == issued.session.user_id)
                .values(preferred_language="ru", onboarding_completed_at=datetime.now(UTC))
            )
            principal = await IdentityService(
                SqlAlchemyIdentityRepository(session)
            ).authenticate_session(issued.secret)
            session.add(
                SocialAccount(
                    id=account,
                    creator_id=principal.creator.id,
                    platform="instagram",
                    external_account_id=f"synthetic-{account}",
                    handle="synthetic_demo",
                    display_name="Синтетический demo — вымышленные данные",
                    raw_payload={},
                    fetched_at=datetime.now(UTC),
                )
            )
            await session.flush()
            session.add(
                SocialConnection(
                    creator_id=principal.creator.id,
                    provider="instagram",
                    social_account_id=account,
                    status="disconnected",
                    granted_scopes=[],
                )
            )
    os.environ["APP_CREATOR_STUDIO_OWNER_ID"] = str(issued.session.user_id)
    os.environ["APP_CREATOR_STUDIO_ENABLED"] = "true"
    os.environ["APP_CREATOR_STUDIO_READ_ENABLED"] = "true"
    get_settings.cache_clear()
    actor = replace(principal, social_account_id=account)
    service = CreatorStudio()
    review_accounts: list[UUID] = []
    if os.environ.get("SB_PERSONALIZATION_REVIEW") == "1":
        from app.dev.personalization_review import prepare_review, refresh_review

        if resume and os.environ.get("SB_REVIEW_RENDER_ONLY") == "1":
            review_accounts = [
                UUID(value)
                for value in {
                    run["account"]
                    for run in json.loads((directory / "review.json").read_text())["runs"]
                }
            ]
        else:
            review_accounts = await (refresh_review if resume else prepare_review)(
                service, actor, directory
            )
    # Fabricated profiles are inserted directly: no analyze/import/media jobs are queued.
    for caption in (
        ()
        if review_accounts
        else (
            "Синтетический пример: неподвижный телефон у окна. "
            "Крупный план кружки, затем общий план стола.",
            "Синтетический пример: убираю кружку, складываю бумаги и освобождаю стол для завтрака.",
        )
    ):
        item = uuid4()
        async with SessionLocal.begin() as session:
            session.add(
                ContentItem(
                    id=item,
                    social_account_id=account,
                    platform="instagram",
                    kind="short_video",
                    external_content_id=f"synthetic-{item}",
                    caption=caption,
                    raw_payload={},
                    fetched_at=datetime.now(UTC),
                    published_at=datetime.now(UTC),
                )
            )
            await session.flush()
            source = await service.source(session, actor.creator.id, item)
            job = StudioJob(
                creator_id=actor.creator.id,
                social_account_id=account,
                user_id=issued.session.user_id,
                session_id=issued.session.id,
                command_id=uuid4(),
                kind="profile",
                target_id=item,
                state="metadata_only",
                request={"synthetic_fixture": True},
                finished_at=datetime.now(UTC),
            )
            session.add(job)
            await session.flush()
            session.add(
                ReelProfileRow(
                    creator_id=actor.creator.id,
                    content_id=item,
                    job_id=job.id,
                    source_token=source["token"],
                    readiness="metadata_only",
                    profile={
                        "schema": "reel-profile-v1",
                        "readiness": "metadata_only",
                        "source": source["identity"],
                        "observations": {},
                        "ai_hypotheses": {},
                        "statistical_facts": [],
                        "missing": ["video_frames", "transcript", "ocr"],
                        "limitations": ["Вымышленный профиль. Медиа не обрабатывались."],
                        "provenance": {"kind": "synthetic_fixture"},
                        "evidence_references": [str(item)],
                    },
                )
            )
    (directory / "session.json").write_text(
        json.dumps({"secret": issued.secret, "account": str(account)})
    )
    (directory / "session.json").chmod(0o600)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    for router in (
        auth_sessions.router,
        onboarding.router,
        account_center.router,
        creator_studio.router,
    ):
        app.include_router(router)

    async def boundary(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.url.path
        if request.method == "POST" and not (
            path == "/api/v1/workspace/studio/notes"
            or re.fullmatch(
                r"/api/v1/workspace/studio/notes/[0-9a-f-]+/(save|generate|delete|restore)", path
            )
            or re.fullmatch(r"/api/v1/workspace/studio/jobs/[0-9a-f-]+/cancel", path)
            or (REVIEW and re.fullmatch(r"/api/v1/workspace/accounts/[0-9a-f-]+/select", path))
            or path in {"/api/v1/auth/onboarding", "/api/v1/auth/logout", "/api/v1/auth/logout-all"}
        ):
            return JSONResponse(
                {"detail": "В synthetic demo это действие отключено"}, status_code=403
            )
        if path.endswith("/avatar"):
            return Response(status_code=404)
        response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    async def ready() -> dict[str, bool]:
        return {"synthetic_only": True}

    async def login() -> Response:
        response = RedirectResponse(f"http://127.0.0.1:{WEB_PORT}/#studio")
        set_session_cookie(response, issued, get_settings())
        return response

    async def policy() -> dict[str, object]:
        return {"enabled": False, "origin": None}

    async def availability() -> dict[str, object]:
        return {"mode": None, "read_only": False}

    async def workspace() -> dict[str, object]:
        # Only a synthetic presentation shell; generation/auth/persistence stay real.
        return {
            "state": "not_connected",
            "connection": {
                "state": "disconnected",
                "connection_id": None,
                "social_account_id": str(account),
                "username": "synthetic_demo",
                "display_name": "Синтетический demo",
                "insights_access": False,
            },
            "import_status": {},
            "analysis": {},
            "results": {},
            "content": [],
            "next_action": None,
            "poll_after_seconds": None,
        }

    async def import_status(account_id: str) -> dict[str, str]:
        return {"state": "idle"}

    app.middleware("http")(boundary)
    for route, handler in (
        ("/synthetic-demo/ready", ready),
        ("/synthetic-demo", login),
        ("/api/v1/auth/pilot-policy", policy),
        ("/api/v1/auth/pilot-availability", availability),
        ("/api/v1/workspace/status", workspace),
        ("/api/v1/social-accounts/instagram/{account_id}/import-status", import_status),
    ):
        app.add_api_route(route, handler, methods=["GET"])

    client = await Client.connect(f"127.0.0.1:{TEMPORAL_PORT}")
    queue = f"synthetic-demo-{uuid4()}"
    launcher = StudioLauncher(client, queue)
    activities = StudioActivities(service)

    async def dispatch_scripts() -> None:
        while True:
            async with SessionLocal() as session:
                ids = list(
                    await session.scalars(
                        select(StudioJob.id).where(
                            StudioJob.kind == "script",
                            StudioJob.state == "queued",
                            StudioJob.social_account_id.in_(review_accounts or [account]),
                        )
                    )
                )
            for identifier in ids:
                await launcher.start(StudioInput(job_id=identifier))
            await asyncio.sleep(0.25)

    async with Worker(
        client,
        task_queue=queue,
        workflows=[CreatorStudioWorkflow],
        activities=[activities.execute, activities.fail],
        max_concurrent_activities=1,
    ):
        dispatch = asyncio.create_task(dispatch_scripts())
        try:
            await uvicorn.Server(
                uvicorn.Config(
                    app, host="127.0.0.1", port=API_PORT, access_log=False, log_level="warning"
                )
            ).serve()
        finally:
            dispatch.cancel()
            await asyncio.gather(dispatch, return_exceptions=True)
            await engine.dispose()


if __name__ == "__main__":
    directory = guard()
    # Verify the physical data directory before the first DDL or migration.
    with psycopg.connect(
        f"host=127.0.0.1 port={DATABASE_PORT} user=sb_demo dbname=postgres", autocommit=True
    ) as connection:
        data = connection.execute("SHOW data_directory").fetchone()
        if not data or Path(data[0]).resolve() != (REVIEW_PG_ROOT or directory) / "data":
            raise RuntimeError("БД не принадлежит этому disposable запуску")
        from psycopg import sql

        if not (REVIEW and os.environ.get("SB_REVIEW_RESUME") == "1"):
            connection.execute(
                sql.SQL("CREATE DATABASE {}").format(
                    sql.Identifier(str(make_url(get_settings().database_url).database))
                )
            )
    config = Config("alembic.ini")
    command.upgrade(config, "head")
    asyncio.run(main(directory))
