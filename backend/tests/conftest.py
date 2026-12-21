"""Ownership metadata and database connections scoped to each test event loop."""

from collections.abc import AsyncIterator

import pytest_asyncio

from app.config import Settings

# Tests use explicit configuration and never load private dotenv files.
Settings.model_config["env_file"] = None

from app.identity.models import User as User  # noqa: E402
from app.infrastructure.database import engine  # noqa: E402


@pytest_asyncio.fixture(autouse=True)
async def close_test_database_connections() -> AsyncIterator[None]:
    # The application engine is global; pytest gives each async test its own loop.
    # Dispose pooled connections before that owning loop closes, including failures.
    try:
        yield
    finally:
        await engine.dispose()
