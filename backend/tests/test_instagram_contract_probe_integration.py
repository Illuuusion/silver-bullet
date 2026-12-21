"""Real Redis proof consumption plus PostgreSQL absence of any durable probe effects."""

import asyncio
from os import environ
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from sqlalchemy import func, select

from app.config import get_settings
from app.creators.models import Creator
from app.identity.models import AuthIdentity, User, UserSession
from app.identity.security import new_secret
from app.infrastructure.oauth_redis import RedisOAuthStateStore
from app.infrastructure.persistence.runtime_state import OutboxEvent, VaultSecret
from app.social.application.errors import OAuthStateError
from app.social.import_models import RecentContentImport
from app.social.models import SocialAccount, SocialConnection
from test_instagram_contract_probe import service
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db


@pytest.mark.integration
@pytest.mark.redis_integration
@pytest.mark.asyncio
async def test_probe_has_no_durable_effect_and_real_redis_replay_is_rejected(
    isolated_migration_db: MigrationDatabase,
) -> None:
    if environ.get("RUN_REDIS_INTEGRATION") != "1":
        pytest.skip("set RUN_REDIS_INTEGRATION=1 for real Redis tests")
    db = isolated_migration_db
    client = Redis.from_url(get_settings().redis_url, decode_responses=True)  # pyright: ignore[reportUnknownMemberType]
    states = RedisOAuthStateStore(client, key_prefix=f"test:contract-probe:{uuid4()}:")
    probe, _, calls = service(states)
    binding = new_secret()
    try:
        url = await probe.start(binding)
        state = parse_qs(urlsplit(url).query)["state"][0]
        results = await asyncio.gather(
            *(probe.complete(state, "test-code", binding) for _ in range(4)),
            return_exceptions=True,
        )
        assert sum(result is None for result in results) == 1
        assert sum(isinstance(result, OAuthStateError) for result in results) == 3
        assert len(calls) == 2
        async with db.sessions() as session:
            for model in (
                User,
                Creator,
                AuthIdentity,
                UserSession,
                SocialAccount,
                SocialConnection,
                RecentContentImport,
                OutboxEvent,
                VaultSecret,
            ):
                assert await session.scalar(select(func.count()).select_from(model)) == 0
    finally:
        await states.close()
