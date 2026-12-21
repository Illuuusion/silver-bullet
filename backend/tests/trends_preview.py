"""Loopback-only, synthetic, disposable preview; never imported by production app.

Uses real sessions, CSRF, account fences and Studio note persistence. No generation,
processing, Instagram routes, credentials, mail, workers or outbox dispatchers exist.
"""

import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import uvicorn
from alembic import command
from fastapi import FastAPI, HTTPException, Request, Response
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from app.config import Settings, get_settings

Settings.model_config["env_file"] = None

from app.api.account_scope import AccountMutation  # noqa: E402
from app.api.product_boundary import ProductBoundaryMiddleware  # noqa: E402
from app.api.routes import auth_sessions, creator_studio, onboarding, trends  # noqa: E402
from app.api.session_auth import SessionCreator, set_session_cookie, validate_origin  # noqa: E402
from app.identity.application import IdentityService  # noqa: E402
from app.identity.contracts import AuthenticatedCreator  # noqa: E402
from app.identity.models import User  # noqa: E402
from app.infrastructure.database import SessionLocal, engine  # noqa: E402
from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository  # noqa: E402
from app.infrastructure.persistence.trends import SqlTrendStore  # noqa: E402
from app.infrastructure.synthetic_trends import SyntheticTrendProvider  # noqa: E402
from app.infrastructure.youtube_trends import YouTubeTrendProvider  # noqa: E402
from app.social.models import SocialAccount  # noqa: E402
from app.trends.service import TrendDiscoveryService  # noqa: E402
from test_media_analysis_artifacts_integration import alembic_config  # noqa: E402

FRESH = os.environ.get("SB_INSTAGRAM_FRESH_PREVIEW") == "1"
VIDEO_FIRST = os.environ.get("SB_HASHTAG_VIDEO_FIRST_PREVIEW") == "1"
HASHTAG = os.environ.get("SB_INSTAGRAM_HASHTAG_PREVIEW") == "1"
YOUTUBE = os.environ.get("SB_YOUTUBE_TRENDS_PREVIEW") == "1"
LIBRARY = os.environ.get("SB_FREE_TREND_LIBRARY_PREVIEW") == "1"
ORIGIN = (
    "http://127.0.0.1:13154"
    if FRESH
    else "http://127.0.0.1:13153"
    if VIDEO_FIRST
    else "http://127.0.0.1:13152"
    if HASHTAG
    else "http://127.0.0.1:13151"
    if LIBRARY
    else "http://127.0.0.1:13150"
    if YOUTUBE
    else "http://127.0.0.1:13149"
)


async def synthetic_youtube() -> YouTubeTrendProvider:
    from youtube_fixtures import transport

    now = datetime.now(UTC)
    async with SessionLocal.begin() as session:
        # Only reached after main validates the dedicated disposable DB identity.
        await session.execute(
            text("""TRUNCATE trend_items, trend_requests, trend_quota,
            trend_tombstones, trend_provider_state""")
        )
    store = SqlTrendStore(SessionLocal)
    provider = YouTubeTrendProvider(store, synthetic=True, transport=transport(now, []))
    await provider.collect(now)
    for item in await store.items(now):
        if item.source_id != "SBdemo00002":
            await store.put(
                (
                    item.model_copy(
                        update={
                            "cover_path": "/trends/study.svg",
                            "rights": item.rights.model_copy(update={"cover": True}),
                        }
                    ),
                ),
                (),
            )
    await engine.dispose()
    return provider


async def owner(initialize: bool) -> UUID:
    async with SessionLocal.begin() as session:
        if initialize:
            repository = SqlAlchemyIdentityRepository(session, verified_instagram=True)
            service = IdentityService(repository)
            user = await service.create_user()
            creator = await service.create_owned_creator(user.id, "Александра")
            await repository.save_onboarding(user.id, "Александра", "ru", datetime.now(UTC))
            session.add(
                SocialAccount(
                    creator_id=creator.id,
                    platform="instagram",
                    external_account_id="synthetic-trends",
                    raw_payload={},
                    fetched_at=datetime.now(UTC),
                )
            )
            value = user.id
        else:
            value = await session.scalar(select(User.id))
            if value is None:
                raise RuntimeError("Synthetic owner missing")
    await engine.dispose()
    return value


def main() -> None:
    settings = get_settings()
    url = make_url(settings.database_url)
    if (
        os.environ.get("SB_TRENDS_PREVIEW") != "1"
        or (url.host, url.port, url.username, url.database)
        != (
            ("127.0.0.1", 58453, "sb_hashtag", "instagram_fresh_disposable")
            if FRESH
            else ("127.0.0.1", 58452, "sb_hashtag", "instagram_video_first_disposable")
            if VIDEO_FIRST
            else ("127.0.0.1", 58451, "sb_hashtag", "instagram_hashtag_disposable")
            if HASHTAG
            else ("127.0.0.1", 58450, "sb_free_trends", "free_trend_library_disposable")
            if LIBRARY
            else ("127.0.0.1", 58449, "sb_youtube", "youtube_trends_preview_disposable")
            if YOUTUBE
            else ("127.0.0.1", 58448, "sb_trends", "trends_preview_disposable")
        )
        or settings.web_origin != ORIGIN
        or settings.instagram_integration_mode != "disabled"
        or settings.instagram_auth_enabled
        or settings.instagram_refresh_enabled
        or settings.instagram_app_secret
        or settings.token_vault_master_key
        or settings.creator_processing_enabled
        or settings.creator_studio_enabled
        or not settings.creator_studio_read_enabled
        or settings.llm_provider != "disabled"
        or not settings.session_dev_cookie_enabled
        or settings.read_only_enabled
        or settings.restricted_pilot_enabled
        or settings.legal_onboarding_enabled
        or settings.youtube_trends_enabled
        or settings.youtube_api_key
    ):
        raise RuntimeError("Preview requires isolated loopback synthetic configuration")
    initialize = os.environ.get("SB_PREVIEW_INITIALIZE") == "1"
    if initialize:
        command.upgrade(alembic_config(), "head")
    owner_id = asyncio.run(owner(initialize))
    base = (
        "/tmp/sb-instagram-fresh-preview"
        if FRESH
        else "/tmp/sb-instagram-video-first-preview"
        if VIDEO_FIRST
        else "/tmp/sb-instagram-hashtag-preview"
        if HASHTAG
        else "/tmp/sb-free-trend-library-preview"
        if LIBRARY
        else "/tmp/sb-youtube-trends-preview"
        if YOUTUBE
        else "/tmp/sb-trends-discovery-preview"
    )
    Path(base + "/database-created").write_text("synthetic-only\n")
    os.environ["APP_CREATOR_STUDIO_OWNER_ID"] = str(owner_id)
    get_settings.cache_clear()
    app = FastAPI(docs_url=None, redoc_url=None)
    if HASHTAG:
        from app.api import session_auth

        def preview_cookie(_settings: Settings) -> str:
            return (
                "sb_fresh_preview_session"
                if FRESH
                else "sb_video_first_preview_session"
                if VIDEO_FIRST
                else "sb_hashtag_preview_session"
            )

        session_auth.session_cookie_name = preview_cookie
        if FRESH:
            onboarding.session_cookie_name = preview_cookie
        from app.infrastructure.instagram_hashtag_trends import InstagramHashtagTrendProvider
        from app.infrastructure.persistence.instagram_hashtags import SqlHashtagStore
        from instagram_hashtag_fixtures import OfflinePreviewHashtagStore, hashtag_transport

        live = settings.instagram_hashtag_live_probe_enabled
        provider_type = InstagramHashtagTrendProvider
        if FRESH and live:
            raise RuntimeError("Fresh preview is offline only")
        if VIDEO_FIRST:
            if live:
                raise RuntimeError("Video-first preview is offline only")
            from instagram_video_first_fixture import VideoFirstPreviewProvider

            provider_type = VideoFirstPreviewProvider
        hashtag_provider = provider_type(
            SqlHashtagStore(SessionLocal) if live else OfflinePreviewHashtagStore(SessionLocal),
            owner_id=owner_id,
            enabled=True,
            credential_path=settings.instagram_hashtag_probe_credentials if live else None,
            synthetic=not live,
            transport=None if live else hashtag_transport(),
        )
        app.dependency_overrides[trends.hashtag_provider] = lambda: hashtag_provider
        if FRESH:
            from app.infrastructure.instagram_manual_search import ManualInstagramSearch
            from app.trends.fresh import FreshFeed
            from instagram_fresh_fixtures import seed_fresh, seed_manual

            async def seeded_fresh() -> FreshFeed:
                fresh = await seed_fresh(SessionLocal)
                await engine.dispose()
                return fresh

            fresh = asyncio.run(seeded_fresh())
            app.dependency_overrides[trends.fresh_feed] = lambda: fresh
            async def seeded_manual() -> ManualInstagramSearch:
                manual = await seed_manual(SessionLocal, owner_id)
                await engine.dispose()
                return manual

            manual = asyncio.run(seeded_manual())
            app.dependency_overrides[trends.manual_instagram_search] = lambda: manual
    if YOUTUBE:
        provider = asyncio.run(synthetic_youtube())
        app.dependency_overrides[trends.get_discovery] = lambda: TrendDiscoveryService(
            SyntheticTrendProvider(), provider
        )
    else:
        app.dependency_overrides[trends.get_discovery] = lambda: TrendDiscoveryService(
            SyntheticTrendProvider()
        )

    async def preview_notes_mutation(principal: AccountMutation) -> AuthenticatedCreator:
        # Preview permits only note editing, with the actual SessionMutation dependency.
        # Both processing flags stay false; generation/analyze handlers also reject them.
        if principal.principal.user.id != owner_id or principal.social_account_id is None:
            raise HTTPException(403)
        return principal

    app.dependency_overrides[creator_studio.studio_mutation] = preview_notes_mutation

    @app.post("/__preview/start")
    async def start(request: Request) -> Response:
        validate_origin(request, get_settings())
        if request.query_params or await request.body():
            raise HTTPException(400)
        async with SessionLocal.begin() as session:
            issued = await IdentityService(SqlAlchemyIdentityRepository(session)).issue_session(
                owner_id
            )
        response = Response(status_code=204)
        set_session_cookie(response, issued, get_settings())
        return response

    @app.get("/api/v1/auth/pilot-policy")
    async def policy() -> dict[str, object]:
        return {"enabled": False, "origin": None}

    @app.get("/api/v1/auth/pilot-availability")
    async def availability() -> dict[str, object]:
        return {"mode": None}

    @app.get("/api/v1/auth/instagram/availability")
    async def instagram() -> dict[str, bool]:
        return {"enabled": False}

    @app.get("/api/v1/auth/legal/documents")
    async def documents() -> dict[str, object]:
        return {"enabled": False, "documents": []}

    @app.get("/api/v1/workspace/accounts")
    async def accounts(principal: SessionCreator) -> dict[str, object]:
        async with SessionLocal() as session:
            account = await session.scalar(
                select(SocialAccount.id).where(SocialAccount.creator_id == principal.creator.id)
            )
        return {
            "active_account_id": account,
            "accounts": [
                {
                    "social_account_id": account,
                    "connection_id": None,
                    "username": "creative.workspace",
                    "platform": "instagram",
                    "state": "not_connected",
                    "avatar_url": None,
                    "last_sync_at": None,
                    "reconnect_required": False,
                }
            ],
        }

    @app.get("/api/v1/workspace/studio/capabilities")
    async def capabilities(principal: SessionCreator) -> dict[str, object]:
        return {
            "generation": False,
            "processing": False,
            "history": True,
            "notes_write": True,
            "import_depths": [10],
        }

    @app.get("/api/v1/workspace/status")
    async def workspace(principal: SessionCreator) -> dict[str, object]:
        account_data = await accounts(principal)
        return {
            "state": "connected_no_import",
            "connection": {
                "state": "not_connected",
                "social_account_id": account_data["active_account_id"],
                "username": "creative.workspace",
            },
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

    # No Instagram route; even a UI connection click cannot invoke a provider.
    @app.get("/api/v1/social-accounts/instagram/{account_id}/import-status")
    async def import_status(account_id: UUID, principal: SessionCreator) -> dict[str, object]:
        return {"state": "idle"}

    for router in (trends.router, creator_studio.router, auth_sessions.router, onboarding.router):
        app.include_router(router)
    _ = (
        start,
        policy,
        availability,
        instagram,
        documents,
        accounts,
        capabilities,
        workspace,
        import_status,
    )
    app.add_middleware(ProductBoundaryMiddleware)
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=(
            18154
            if FRESH
            else 18153
            if VIDEO_FIRST
            else 18152
            if HASHTAG
            else 18151
            if LIBRARY
            else 18150
            if YOUTUBE
            else 18149
        ),
        access_log=False,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
