"""Закрытый synthetic API для browser-проверки юридического onboarding, без providers."""

import asyncio
import json
import os
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import psycopg
import uvicorn
from alembic import command
from fastapi import FastAPI
from sqlalchemy.engine import make_url

from app.config import Settings, get_settings

Settings.model_config["env_file"] = None

from app.api.email_auth import get_email_auth  # noqa: E402
from app.api.product_boundary import ProductBoundaryMiddleware  # noqa: E402
from app.api.routes import (  # noqa: E402
    auth_email,
    auth_legal,
    auth_pilot,
    auth_sessions,
    onboarding,
)
from app.identity.application import CompleteVerifiedSignup, IdentityService  # noqa: E402
from app.identity.email import EmailAuthentication, EmailPolicy, SignInMail  # noqa: E402
from app.identity.security import aware_now, new_secret  # noqa: E402
from app.infrastructure.database import SessionLocal, engine  # noqa: E402
from app.infrastructure.persistence.identity import (  # noqa: E402
    SqlAlchemyIdentityRepository,
    SqlAlchemyIdentityUnitOfWork,
)
from app.infrastructure.persistence.legal import LegalDocument  # noqa: E402
from test_media_analysis_artifacts_integration import alembic_config  # noqa: E402

EMAIL = "browser@example.invalid"
RECEIPT = Path("/tmp/sb-legal-browser-session.json")


class LocalLimiter:
    async def allow(self, key: str, limit: int, window_seconds: int) -> bool:
        return True


class NoMail:
    async def enqueue(self, challenge_id: UUID, mail: SignInMail) -> None:
        raise RuntimeError("Browser fixture never sends email")


def completion() -> EmailAuthentication:
    return EmailAuthentication(
        SqlAlchemyIdentityUnitOfWork(),
        NoMail(),
        LocalLimiter(),
        EmailPolicy(frozenset([EMAIL]), "http://127.0.0.1:13138"),
    )


async def seed() -> None:
    issued = await CompleteVerifiedSignup(SqlAlchemyIdentityUnitOfWork()).execute(
        "legacy@example.invalid", "Синтетический пользователь"
    )
    binding = new_secret()
    async with SessionLocal.begin() as session:
        service = IdentityService(SqlAlchemyIdentityRepository(session))
        challenge = await service.create_login_challenge(EMAIL, browser_binding=binding)
        for kind, doc_id in (("agreement", "user-agreement"), ("privacy", "privacy-policy")):
            content = f"# Синтетический документ: {kind}\n\n"
            content += "Только вымышленные данные browser-теста.\n\n"
            content += "\n\n".join(
                f"## Раздел {i}\n\n"
                + "Синтетический текст для проверки чтения на мобильном экране. " * 8
                for i in range(1, 6)
            )
            row = LegalDocument(
                document_id=doc_id,
                version="synthetic-browser-1",
                language="ru",
                kind=kind,
                title="Синтетический документ",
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
    RECEIPT.write_text(
        json.dumps({"legacy_session": issued.secret, "binding": binding, "token": challenge.secret})
    )
    RECEIPT.chmod(0o600)
    # Uvicorn owns another event loop; never carry asyncpg pooled connections
    # created by the seed loop into the request loop.
    await engine.dispose()


def main() -> None:
    url = make_url(get_settings().database_url)
    if (
        os.environ.get("RUN_LEGAL_BROWSER") != "1"
        or (url.host, url.port, url.username, url.database)
        != ("127.0.0.1", 58438, "sb_legal", "legal_browser_disposable")
        or get_settings().instagram_integration_mode != "disabled"
        or get_settings().creator_processing_enabled
        or get_settings().legal_onboarding_enabled
        or get_settings().read_only_enabled
        or get_settings().restricted_pilot_enabled
    ):
        raise RuntimeError("Только новый synthetic legal browser environment")
    with psycopg.connect(
        url.set(drivername="postgresql", database="postgres").render_as_string(hide_password=False),
        autocommit=True,
    ) as connection:
        connection.execute('CREATE DATABASE "legal_browser_disposable"')
    command.upgrade(alembic_config(), "head")
    asyncio.run(seed())
    os.environ["APP_LEGAL_ONBOARDING_ENABLED"] = "true"
    get_settings.cache_clear()
    app = FastAPI()
    for router in (
        auth_email.router,
        auth_legal.router,
        auth_sessions.router,
        auth_pilot.router,
        onboarding.router,
    ):
        app.include_router(router)
    app.dependency_overrides[get_email_auth] = completion

    async def policy() -> dict[str, object]:
        return {"enabled": False, "origin": None}

    async def instagram() -> dict[str, bool]:
        return {"enabled": False}

    app.add_api_route("/api/v1/auth/pilot-policy", policy)
    app.add_api_route("/api/v1/auth/instagram/availability", instagram)

    app.add_middleware(ProductBoundaryMiddleware)
    uvicorn.run(app, host="127.0.0.1", port=18138, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
