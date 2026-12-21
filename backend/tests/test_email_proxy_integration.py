"""Actual production Next HTTP -> Uvicorn -> PostgreSQL completion boundary."""

import asyncio
import os
import shutil
import socket
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest
import uvicorn
from fastapi import Request
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.email_auth import get_email_auth
from app.config import Settings, get_settings
from app.identity import models as m
from app.identity.email import EmailAuthentication
from app.infrastructure.database import get_session
from app.infrastructure.email import CapturingEmailSender
from app.main import app
from test_email_auth_integration import EMAIL, POLICY, auth, counts, dispatch_mail, token
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_duplicate_keys_through_actual_next_proxy(
    isolated_migration_db: MigrationDatabase,
) -> None:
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
            for body in (
                '{"token":"invalid","token":"' + proof + '"}',
                '{"token":"' + proof + '","token":"invalid"}',
                '{"token":"' + proof + '","extra":1,"extra":2}',
                '{"token":',
            ):
                response = await client.post(
                    "/api/auth/email/complete", content=body, headers=headers
                )
                assert response.status_code == 400 and "set-cookie" not in response.headers
                assert proof not in response.text
                assert await counts(db) == [0, 0, 0, 0, 0]
                async with db.sessions() as session:
                    assert await session.scalar(select(m.LoginChallenge.consumed_at)) is None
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
            assert set(observed) == {"127.0.0.1"}
            assert (await client.get("/dev/operator")).status_code == 404
    finally:
        if web is not None and web.returncode is None:
            web.terminate()
            await asyncio.wait_for(web.wait(), timeout=10)
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=10)
        backend_socket.close()
        app.dependency_overrides.clear()
