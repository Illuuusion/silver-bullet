"""Development proof replacement uses real PostgreSQL and ordinary browser auth."""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.browser_connections import get_browser_connections
from app.api.routes.auth_dev import get_development_login
from app.api.routes.workspace import get_workspace
from app.config import Settings, get_settings
from app.creators.models import Creator
from app.identity import models as m
from app.identity.dev_auth import DEV_USER_ID, DevelopmentLogin
from app.identity.security import digest
from app.infrastructure.database import get_session
from app.infrastructure.oauth_local import InMemoryOAuthStateStore
from app.infrastructure.persistence.browser_connections import (
    SqlAlchemyBrowserConnectionPersistence,
)
from app.infrastructure.persistence.creator_workspace import GetCreatorWorkspace
from app.infrastructure.persistence.identity import SqlAlchemyIdentityUnitOfWork
from app.infrastructure.platforms.instagram.mock_connection import MockInstagramConnectionProvider
from app.main import app
from app.social.application.browser_connections import BrowserSocialConnections
from app.social.application.connections import StartSocialConnection
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
ORIGIN = "https://dev-test.trycloudflare.com"


async def test_development_login_normal_session_lifecycle(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        web_origin=ORIGIN,
        dev_auth_bypass_enabled=True,
    )

    async def session_dependency() -> AsyncIterator[AsyncSession]:
        async with db.sessions() as session:
            yield session

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_session] = session_dependency
    app.dependency_overrides[get_development_login] = lambda: DevelopmentLogin(
        SqlAlchemyIdentityUnitOfWork(db.sessions)
    )
    app.dependency_overrides[get_workspace] = lambda: GetCreatorWorkspace(
        basic_scope="basic", insights_scope="insights", sessions=db.sessions
    )
    headers = {"Origin": ORIGIN}
    states = InMemoryOAuthStateStore()
    provider = MockInstagramConnectionProvider(ORIGIN, "development-resource")
    connections = BrowserSocialConnections(
        StartSocialConnection(provider, states, state_ttl=timedelta(minutes=5)),
        provider,
        provider,
        states,
        SqlAlchemyBrowserConnectionPersistence(
            None, basic_scope="basic", insights_scope="insights", sessions=db.sessions
        ),
        redirect_uri=ORIGIN + "/connect/instagram/callback",
        basic_scope="basic",
        insights_scope="insights",
    )
    app.dependency_overrides[get_browser_connections] = lambda: connections
    try:
        # Neither email orchestration nor AWS can participate in this flow.
        with (
            patch("app.identity.email.EmailAuthentication.start", side_effect=AssertionError),
            patch("app.identity.email.EmailAuthentication.complete", side_effect=AssertionError),
            patch("app.infrastructure.email.SESEmailSender.send", side_effect=AssertionError),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client:
                assert (await client.get("/api/v1/auth/session")).status_code == 401
                assert (await client.get("/api/v1/auth/dev-login")).json() == {"enabled": True}
                for invalid in ({}, {"Origin": "https://wrong.example"}):
                    assert (
                        await client.post("/api/v1/auth/dev-login", headers=invalid)
                    ).status_code == 403
                for field in ("user_id", "creator_id", "email", "subject"):
                    assert (
                        await client.post(
                            "/api/v1/auth/dev-login", headers=headers, json={field: "foreign"}
                        )
                    ).status_code == 400
                    assert (
                        await client.post(
                            "/api/v1/auth/dev-login?" + field + "=foreign", headers=headers
                        )
                    ).status_code == 400
                response = await client.post("/api/v1/auth/dev-login", headers=headers)
                assert response.status_code == 204 and not response.content
                cookie = response.headers["set-cookie"]
                assert cookie.startswith("__Host-superapp_session=")
                for attribute in ("Secure", "HttpOnly", "SameSite=lax", "Path=/", "expires="):
                    assert attribute in cookie
                assert "domain=" not in cookie.lower()
                secret = client.cookies.get("__Host-superapp_session")
                bootstrap = (await client.get("/api/v1/auth/session")).json()
                assert bootstrap["user_id"] == str(DEV_USER_ID)
                csrf_headers = {**headers, "X-CSRF-Token": bootstrap["csrf_token"]}
                async with db.sessions() as session:
                    row = await session.scalar(select(m.UserSession))
                    assert row is not None and secret is not None
                    assert row.secret_digest == digest("session", secret)
                    assert row.secret_digest != secret
                    assert (
                        await session.scalar(select(func.count()).select_from(m.AuthIdentity)) == 0
                    )
                    assert (
                        await session.scalar(select(func.count()).select_from(m.LoginChallenge))
                        == 0
                    )
                assert (await client.get("/api/v1/onboarding")).status_code == 200
                assert (await client.get("/api/v1/workspace/status")).status_code == 200
                # The unchanged Instagram mutation receives this ordinary cookie
                # principal and requires its CSRF. No provider exchange is executed.
                assert (
                    await client.post("/api/v1/social-connections/instagram/start", headers=headers)
                ).status_code == 403
                assert (
                    await client.post(
                        "/api/v1/social-connections/instagram/start", headers=csrf_headers
                    )
                ).status_code == 200
                # Existing session mutations still enforce CSRF, including replacement.
                assert (
                    await client.post("/api/v1/auth/dev-login", headers=headers)
                ).status_code == 403
                assert (
                    await client.post("/api/v1/auth/logout", headers=headers)
                ).status_code == 403
                assert (
                    await client.post("/api/v1/auth/logout", headers=csrf_headers)
                ).status_code == 204
                assert (await client.get("/api/v1/auth/session")).status_code == 401
                assert (
                    await client.post("/api/v1/auth/dev-login", headers=headers)
                ).status_code == 204
                second = (await client.get("/api/v1/auth/session")).json()
                assert second["creator_id"] == bootstrap["creator_id"]
                csrf_headers["X-CSRF-Token"] = second["csrf_token"]
                # Normal login replacement revokes the prior browser session.
                assert (
                    await client.post("/api/v1/auth/dev-login", headers=csrf_headers)
                ).status_code == 204
                third = (await client.get("/api/v1/auth/session")).json()
                csrf_headers["X-CSRF-Token"] = third["csrf_token"]
                # Another browser's session must also be revoked by logout-all.
                other = await DevelopmentLogin(SqlAlchemyIdentityUnitOfWork(db.sessions)).execute()
                assert (
                    await client.post("/api/v1/auth/logout-all", headers=csrf_headers)
                ).status_code == 204
                assert (await client.get("/api/v1/auth/session")).status_code == 401
                client.cookies.set("__Host-superapp_session", other.secret)
                assert (await client.get("/api/v1/auth/session")).status_code == 401
                client.cookies.clear()
                assert (
                    await client.get(
                        "/api/v1/workspace/status", headers={"Authorization": "Bearer ignored"}
                    )
                ).status_code == 401
                assert (
                    await client.post("/api/v1/social-connections/instagram/start", headers=headers)
                ).status_code == 401
            async with db.sessions() as session:
                assert await session.scalar(select(func.count()).select_from(m.User)) == 1
                assert await session.scalar(select(func.count()).select_from(Creator)) == 1
                assert await session.scalar(select(func.count()).select_from(m.UserSession)) == 4
                assert all(
                    row.revoked_at is not None
                    for row in (await session.scalars(select(m.UserSession))).all()
                )
    finally:
        app.dependency_overrides.clear()


async def test_concurrent_fixture_reuse(isolated_migration_db: MigrationDatabase) -> None:
    db = isolated_migration_db
    issued = await asyncio.gather(
        *(DevelopmentLogin(SqlAlchemyIdentityUnitOfWork(db.sessions)).execute() for _ in range(3))
    )
    assert {item.session.user_id for item in issued} == {DEV_USER_ID}
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(m.User)) == 1
        assert await session.scalar(select(func.count()).select_from(Creator)) == 1
