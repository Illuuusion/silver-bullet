"""Production composition: disabled Instagram and explicitly enabled YouTube cache."""

from datetime import datetime
from functools import lru_cache

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.infrastructure.database import SessionLocal
from app.infrastructure.instagram_hashtag_trends import InstagramHashtagTrendProvider
from app.infrastructure.instagram_manual_search import ManualInstagramSearch
from app.infrastructure.instagram_service_auth import FacebookServiceAuth, ServiceSettings
from app.infrastructure.persistence.instagram_hashtags import SqlHashtagStore
from app.infrastructure.persistence.trends import SqlTrendStore
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.infrastructure.youtube_trends import YouTubeTrendProvider
from app.trends.contracts import ProviderInfo, TrendItem
from app.trends.fresh import FreshFeed
from app.trends.service import TrendDiscoveryService


class InstagramTrendProvider:
    """Capability placeholder. Never reads an owner's Instagram connection."""

    def info(self) -> ProviderInfo:
        return ProviderInfo(
            id="instagram",
            name="Instagram",
            platform="instagram",
            synthetic=False,
            active=False,
            max_age_hours=24,
            growth_allowed=False,
            status="disabled",
        )

    async def discover(self, now: datetime) -> tuple[TrendItem, ...]:
        return ()


def youtube_provider() -> YouTubeTrendProvider:
    settings = get_settings()
    return YouTubeTrendProvider(
        SqlTrendStore(SessionLocal),
        enabled=settings.youtube_trends_enabled and not settings.read_only_enabled,
        policy_ready=settings.youtube_trends_policy_ready,
        api_key=settings.youtube_api_key.get_secret_value() if settings.youtube_api_key else None,
    )


def discovery_service() -> TrendDiscoveryService:
    # Public discovery is paused. Keep the YouTube adapter for a separately approved rollout.
    return TrendDiscoveryService(InstagramTrendProvider())


def hashtag_provider() -> InstagramHashtagTrendProvider:
    settings = get_settings()
    return InstagramHashtagTrendProvider(
        SqlHashtagStore(SessionLocal),
        owner_id=settings.creator_studio_owner_id,
        enabled=(
            settings.instagram_hashtag_live_probe_enabled
            and not settings.read_only_enabled
            and settings.web_origin == "http://127.0.0.1:13152"
            and settings.instagram_integration_mode == "disabled"
            and not settings.instagram_auth_enabled
            and not settings.creator_processing_enabled
            and not settings.creator_studio_enabled
            and settings.llm_provider == "disabled"
        ),
        credential_path=settings.instagram_hashtag_probe_credentials,
    )


def fresh_feed() -> FreshFeed:
    from app.infrastructure.instagram_service_auth import ServiceSettings

    config = ServiceSettings()
    return FreshFeed(
        SqlHashtagStore(SessionLocal), config.namespace, enabled=config.collection_allowed
    )


def manual_instagram_search() -> ManualInstagramSearch:
    config = ServiceSettings()
    sessions = (
        service_sessions(config.database_url.get_secret_value())
        if config.database_url
        else SessionLocal
    )
    store = SqlHashtagStore(sessions)
    auth = (
        FacebookServiceAuth(
            config,
            store,
            PostgresEncryptedTokenVault(config.vault_key.get_secret_value(), sessions),
        )
        if (
            config.collection_allowed
            or (config.owner_test_allowed and config.operator_search_enabled)
        )
        and config.vault_key
        and config.app_secret
        else None
    )
    return ManualInstagramSearch(
        config,
        store,
        InstagramHashtagTrendProvider(store, service_config=config),
        auth,
        read_only=get_settings().read_only_enabled,
    )


@lru_cache
def service_sessions(url: str) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(create_async_engine(url, pool_pre_ping=True), expire_on_commit=False)
