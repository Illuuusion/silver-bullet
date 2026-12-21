import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.product_boundary import ProductBoundaryMiddleware
from app.config import get_settings
from app.infrastructure.database import close_database


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    # Do not enable HTTP client INFO logs: provider URLs can contain credentials.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    application_logger = logging.getLogger("app")
    application_logger.setLevel(logging.INFO)
    if not application_logger.hasHandlers():
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        application_logger.addHandler(handler)
    settings = get_settings()
    if settings.temporary_pilot_enabled or settings.read_only_enabled:
        # Pilot starts no mail/OAuth resources or background tasks.
        try:
            yield
        finally:
            await close_database()
        return
    from app.api.dependencies import close_oauth_resources
    from app.api.email_auth import close_email_auth_resources, email_dispatcher

    dispatch_task = (
        asyncio.create_task(email_dispatcher(settings).run())
        if settings.pilot_email_allowlist
        else None
    )
    try:
        yield
    finally:
        if dispatch_task is not None:
            dispatch_task.cancel()
            with suppress(asyncio.CancelledError):
                await dispatch_task
        await close_email_auth_resources()
        await close_oauth_resources()
        await close_database()


if get_settings().real_user_pilot_enabled and get_settings().real_user_pilot_role != "api":
    raise ValueError("Only the real-user API role may serve HTTP")
app = FastAPI(title="Creator Strategist API", version="0.1.0", lifespan=lifespan)
if get_settings().restricted_pilot_enabled:
    from app.api.routes.auth_sessions import router as sessions_router
    from app.api.routes.health import router as health_router
    from app.api.routes.onboarding import router as onboarding_router
    from app.api.routes.workspace import router as workspace_router

    for pilot_router in (sessions_router, health_router, onboarding_router, workspace_router):
        app.include_router(pilot_router)
    if get_settings().real_user_pilot_enabled:
        from app.api.routes.account_center import router as account_center_router
        from app.api.routes.creator_studio import router as studio_router
        from app.api.routes.recent_import import router as import_router
        from app.api.routes.social_connections import router as connections_router

        app.include_router(account_center_router)
        app.include_router(import_router)
        app.include_router(connections_router)
        app.include_router(studio_router)
else:
    from app.api.router import api_router

    app.include_router(api_router)
if get_settings().environment == "development":
    from app.api.routes.instagram_contract_probe import router as contract_probe_router

    app.include_router(contract_probe_router)
app.add_middleware(ProductBoundaryMiddleware)
web_origin = get_settings().web_origin
if web_origin:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[web_origin],
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "X-Social-Account-Id"],
    )

from app.api.pilot import PilotBoundaryMiddleware  # noqa: E402
from app.api.routes.auth_pilot import router as auth_pilot_router  # noqa: E402

app.include_router(auth_pilot_router)
from app.api.routes.auth_legal import router as legal_router  # noqa: E402

app.include_router(legal_router)
app.add_middleware(PilotBoundaryMiddleware)
