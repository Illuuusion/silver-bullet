"""Loopback HTTPS production server, disposable DB and mandatory synthetic Meta transport."""

import asyncio
import base64
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import uvicorn
from alembic import command
from alembic.config import Config
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import SecretStr
from sqlalchemy.engine import make_url
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response, StreamingResponse

from app.config import Settings

Settings.model_config["env_file"] = None

from app.api.instagram_service_operator import (  # noqa: E402
    COOKIE,
    PREFIX,
    OperatorSettings,
    create_operator_app,
    render_dashboard,
)
from app.infrastructure.database import SessionLocal, engine  # noqa: E402
from app.infrastructure.instagram_service_auth import SCOPES, FacebookServiceAuth  # noqa: E402
from app.infrastructure.instagram_service_operator import InstagramServiceOperator  # noqa: E402
from app.infrastructure.persistence.instagram_hashtags import SqlHashtagStore  # noqa: E402
from app.infrastructure.token_vault import PostgresEncryptedTokenVault  # noqa: E402

BASE = Path("/tmp/sb-instagram-service-preview")
ORIGIN = "https://127.0.0.1:13155"


class SyntheticOperator(InstagramServiceOperator):
    async def start(self, now: datetime, binding: str) -> str:
        url = await super().start(now, binding)
        state = parse_qs(urlsplit(url).query)["state"][0]
        return PREFIX + "/synthetic-consent?" + urlencode({"state": state})


def main() -> None:
    url = make_url(os.environ["APP_DATABASE_URL"])
    if os.environ.get("SB_INSTAGRAM_SERVICE_PREVIEW") != "1" or (
        url.host,
        url.port,
        url.username,
        url.database,
    ) != (
        ("127.0.0.1", 58453, "sb_hashtag", "instagram_service_disposable")
        if os.environ.get("SB_PREVIEW_SHARED_DISPOSABLE_PG") == "1"
        else ("127.0.0.1", 58454, "sb_service", "instagram_service_disposable")
    ):
        raise RuntimeError("Only the dedicated disposable preview database is allowed")
    if any(
        os.environ.get(key)
        for key in (
            "SB_IG_SERVICE_APP_SECRET",
            "SB_IG_SERVICE_VAULT_KEY",
            "APP_INSTAGRAM_APP_SECRET",
            "APP_TOKEN_VAULT_MASTER_KEY",
            "RUN_POSTGRES_INTEGRATION",
        )
    ):
        raise RuntimeError("Preview rejects inherited credentials and integration flags")
    logging.disable(logging.CRITICAL)
    migration = Config("alembic.ini")
    migration.set_main_option("script_location", "alembic")
    command.upgrade(migration, "head")
    credentials = json.loads(BASE.joinpath("operator-access.json").read_text())
    config = OperatorSettings(
        enabled=True,
        app_id="10001",
        page_id="10002",
        ig_user_id="10003",
        owner_approved=True,
        policy_approved=True,
        app_secret=SecretStr("synthetic-meta-app-secret"),
        redirect_uri=ORIGIN + PREFIX + "/callback",
        operator_password=SecretStr(credentials["password"]),
        operator_expires_at=datetime.fromisoformat(credentials["expires_at"]),
    )
    key_file = BASE / "vault.key"
    if not key_file.exists():
        key_file.write_text(base64.urlsafe_b64encode(os.urandom(32)).decode())
        key_file.chmod(0o600)
    store = SqlHashtagStore(SessionLocal)

    def meta(req: httpx.Request) -> httpx.Response:
        # Only MockTransport is reachable; no network fallback is provided.
        if req.url.host != "graph.facebook.com":
            raise RuntimeError("Unexpected synthetic request")
        now = datetime.now(UTC)
        if req.url.path.endswith("debug_token"):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "app_id": config.app_id,
                        "type": "USER",
                        "is_valid": True,
                        "user_id": "999999999",
                        "scopes": sorted(SCOPES),
                        "expires_at": int((now + timedelta(days=60)).timestamp()),
                        "data_access_expires_at": int((now + timedelta(days=90)).timestamp()),
                    }
                },
            )
        if req.url.path.endswith(config.page_id):
            return httpx.Response(
                200,
                json={
                    "id": config.page_id,
                    "instagram_business_account": {"id": config.ig_user_id},
                },
            )
        if req.url.path.endswith("oauth/access_token"):
            return httpx.Response(200, json={"access_token": "synthetic-preview-service-token"})
        raise RuntimeError("Unexpected synthetic endpoint")

    auth = FacebookServiceAuth(
        config,
        store,
        PostgresEncryptedTokenVault(key_file.read_text(), SessionLocal),
        transport=httpx.MockTransport(meta),
    )
    operator = SyntheticOperator(auth, store)
    app = create_operator_app(config, operator)

    async def seed() -> None:
        now = datetime.now(UTC)
        state = parse_qs(urlsplit(await auth.start(now, "preview-seed")).query)["state"][0]
        await auth.connect(state, SecretStr("synthetic-code"), now, "preview-seed")
        await engine.dispose()

    asyncio.run(seed())

    @app.get(PREFIX + "/synthetic-consent")
    async def consent(request: Request) -> HTMLResponse:
        # Synthetic-only local consent; the real start still constructs Meta's standard URL.
        state = request.query_params.get("state", "")
        if len(state) != 43 or not request.cookies.get(COOKIE):
            raise HTTPException(400, "invalid_synthetic_state")
        return HTMLResponse(
            '<html lang="ru"><head><meta name="viewport" '
            'content="width=device-width,initial-scale=1">'
            f'<link rel="stylesheet" href="{PREFIX}/style.css"></head>'
            '<body><main><section class="card">'
            '<div class="eyebrow">SYNTHETIC · META НЕ ВЫЗЫВАЕТСЯ</div>'
            "<h1>Тестовое согласие владельца</h1>"
            "<p>Проверка полного start/callback с синтетическими ответами.</p>"
            f'<form method="get" action="{PREFIX}/callback">'
            f'<input type="hidden" name="state" value="{escape(state)}">'
            '<input type="hidden" name="code" value="synthetic-code">'
            '<button class="primary">Подтвердить синтетический вход</button>'
            "</form></section></main></body></html>"
        )

    @app.get(PREFIX + "/preview/{scenario}")
    async def scenario_page(scenario: str, request: Request) -> HTMLResponse:
        result = await operator.status(datetime.now(UTC))
        if scenario not in {"active", "expiring_soon", "reconnect_required", "access_revoked"}:
            raise HTTPException(404)
        result["state"] = scenario
        if scenario == "expiring_soon":
            result["expires_at"] = (datetime.now(UTC) + timedelta(days=3)).isoformat()
        if scenario in {"reconnect_required", "access_revoked"}:
            result["expires_at"] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        return HTMLResponse(render_dashboard(result, request.cookies.get(COOKIE, ""), "", config))

    @app.middleware("http")
    async def preview_banner(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        if response.status_code != 200 or not response.headers.get("content-type", "").startswith(
            "text/html"
        ):
            return response
        body = b"".join(
            [
                chunk.encode() if isinstance(chunk, str) else bytes(chunk)
                async for chunk in cast(StreamingResponse, response).body_iterator
            ]
        )
        banner = (
            '<nav class="card" aria-label="Синтетические состояния">'
            "<strong>SYNTHETIC · Meta не вызывается</strong>"
            "<p>Только отдельная preview-БД. Состояния ниже — демонстрационные примеры.</p>"
        )
        for state, label in (
            ("active", "Подключено"),
            ("expiring_soon", "Скоро истекает"),
            ("reconnect_required", "Повторная авторизация"),
            ("access_revoked", "Доступ отозван"),
        ):
            banner += f'<a href="{PREFIX}/preview/{state}">{label}</a> · '
        banner += f'<a href="{PREFIX}">Текущее synthetic-подключение</a></nav>'
        headers = dict(response.headers)
        headers.pop("content-length", None)
        return HTMLResponse(
            body.replace(b"<main>", ("<main>" + banner).encode(), 1), headers=headers
        )

    _ = (consent, scenario_page, preview_banner)
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=13155,
        proxy_headers=False,
        access_log=False,
        ssl_keyfile=str(BASE / "tls.key"),
        ssl_certfile=str(BASE / "tls.crt"),
        log_level="critical",
    )


if __name__ == "__main__":
    main()
