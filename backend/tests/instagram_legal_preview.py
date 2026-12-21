"""Isolated owner preview. Never imported by the production router/provider.

Requires a fresh cluster, one exact loopback database and no environment files.
No provider, workers, outbox dispatcher, mail, AI or owner data is configured.
"""

import asyncio
import os
from datetime import timedelta
from hashlib import sha256

import uvicorn
from alembic import command
from fastapi import FastAPI, HTTPException, Request, Response
from sqlalchemy.engine import make_url

from app.config import Settings, get_settings

Settings.model_config["env_file"] = None

from app.api.instagram_legal import pending_cookie  # noqa: E402
from app.api.product_boundary import ProductBoundaryMiddleware  # noqa: E402
from app.api.routes import auth_legal, auth_sessions, onboarding  # noqa: E402
from app.api.session_auth import SessionCreator, clear_session_cookie, validate_origin  # noqa: E402
from app.identity.application import IdentityService  # noqa: E402
from app.identity.security import aware_now  # noqa: E402
from app.infrastructure.database import SessionLocal, engine  # noqa: E402
from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository  # noqa: E402
from app.infrastructure.persistence.instagram_legal import restrict_to_legal  # noqa: E402
from app.infrastructure.persistence.legal import (  # noqa: E402
    LegalDocument,
    active_documents,
    draft_documents,
    projection,
)
from test_media_analysis_artifacts_integration import alembic_config  # noqa: E402

ORIGIN = "http://127.0.0.1:13139"


async def seed() -> None:
    async with SessionLocal.begin() as session:
        for draft in draft_documents():
            # Explicitly fictional instrument; real drafts remain unapproved.
            content = (
                f"# {draft['title']}\n\n"
                "Это синтетический текст исключительно для локальной проверки интерфейса. "
                "Он не является договором или политикой действующего сервиса. "
                "Подтверждение относится только к вымышленному аккаунту.\n\n"
                "Настоящие проекты документов доступны по постоянным ссылкам "
                "/legal/terms и /legal/privacy и пока не утверждены."
            )
            row = LegalDocument(
                document_id=str(draft["document_id"]),
                version="local-review-1",
                language="ru",
                kind=str(draft["kind"]),
                title=str(draft["title"]),
                content=content,
                sha256=sha256(content.encode()).hexdigest(),
                status="draft",
                effective_at=aware_now() - timedelta(days=1),
            )
            session.add(row)
            await session.flush()
            row.status = "approved"
            await session.flush()
            row.status = "active"
            await session.flush()
    await engine.dispose()


def main() -> None:
    settings = get_settings()
    url = make_url(settings.database_url)
    if (
        os.environ.get("SB_ISOLATED_LEGAL_PREVIEW") != "1"
        or (url.host, url.port, url.username, url.database)
        != ("127.0.0.1", 58438, "sb_legal", "instagram_preview_disposable")
        or settings.web_origin != ORIGIN
        or settings.instagram_integration_mode != "disabled"
        or settings.instagram_auth_enabled
        or settings.instagram_refresh_enabled
        or settings.instagram_app_secret
        or settings.token_vault_master_key
        or settings.creator_processing_enabled
        or settings.creator_studio_enabled
        or not settings.legal_onboarding_enabled
        or not settings.session_dev_cookie_enabled
        or settings.read_only_enabled
        or settings.restricted_pilot_enabled
    ):
        raise RuntimeError("Preview requires isolated loopback synthetic configuration")
    # Controller creates the empty database. Never reuse/migrate a populated runtime.
    if os.environ.get("SB_PREVIEW_INITIALIZE") == "1":
        command.upgrade(alembic_config(), "head")
        asyncio.run(seed())
    app = FastAPI(docs_url=None, redoc_url=None)

    @app.get("/api/v1/auth/legal/documents")
    async def catalog() -> dict[str, object]:
        async with SessionLocal() as session:
            return {
                "enabled": True,
                "documents": draft_documents()
                + [projection(row) for row in await active_documents(session)],
            }

    @app.post("/__preview/start")
    async def start(request: Request) -> Response:
        validate_origin(request, settings)
        if request.query_params or await request.body():
            raise HTTPException(400)
        async with SessionLocal.begin() as session:
            repository = SqlAlchemyIdentityRepository(session, verified_instagram=True)
            service = IdentityService(repository)
            user = await service.create_user()
            await service.create_owned_creator(user.id, "Александра")
            await repository.save_onboarding(user.id, "Александра", "ru", aware_now())
            issued = await restrict_to_legal(session, await service.issue_session(user.id))
        response = Response(status_code=204)
        clear_session_cookie(response, settings)
        pending_cookie(response, settings, issued)
        return response

    @app.get("/api/v1/auth/pilot-policy")
    async def policy() -> dict[str, object]:
        return {"enabled": False, "origin": None}

    @app.get("/api/v1/auth/pilot-availability")
    async def availability() -> dict[str, object]:
        return {"mode": None, "legal_onboarding": True}

    @app.get("/api/v1/auth/instagram/availability")
    async def instagram() -> dict[str, bool]:
        return {"enabled": False, "development_probe": False}

    @app.get("/api/v1/workspace/accounts")
    async def accounts(principal: SessionCreator) -> dict[str, object]:
        # The actual session dependency enforces acceptance, including API access.
        return {"accounts": [], "active_account_id": None}

    @app.get("/api/v1/workspace/studio/capabilities")
    async def capabilities(principal: SessionCreator) -> dict[str, object]:
        return {
            "generation": False,
            "processing": False,
            "history": True,
            "notes_write": False,
            "import_depths": [10],
        }

    @app.get("/api/v1/workspace/studio/history")
    async def history(principal: SessionCreator) -> dict[str, object]:
        return {"notes": [], "jobs": [], "deleted_notes": []}

    @app.get("/api/v1/workspace/status")
    async def workspace(principal: SessionCreator) -> dict[str, object]:
        return {
            "state": "no_instagram",
            "connection": {"state": "not_connected", "provider": "instagram"},
            "import_status": {
                "state": "idle",
                "discovered_count": 0,
                "imported_count": 0,
                "skipped_count": 0,
                "last_completed_at": None,
            },
            "analysis": {
                "scope": "recent_account_content",
                "limit": 50,
                "total_imported": 0,
                "queued_count": 0,
                "running_count": 0,
                "completed_count": 0,
                "failed_count": 0,
                "waiting_count": 0,
                "latest_completed_at": None,
            },
            "results": {"decision_available": False, "representation_count": 0, "decision": None},
            "content": [],
            "next_action": "connect_instagram",
            "poll_after_seconds": None,
        }

    for router in (auth_legal.router, auth_sessions.router, onboarding.router):
        app.include_router(router)
    # Decorator registration owns these handlers. Keep references visible to type checks.
    _ = catalog, start, policy, availability, instagram, accounts, capabilities, history, workspace
    app.add_middleware(ProductBoundaryMiddleware)
    uvicorn.run(app, host="127.0.0.1", port=18139, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
