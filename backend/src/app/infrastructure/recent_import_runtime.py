"""Composition for the bounded Stage 16B import; real mode requires attestation."""

from app.config import get_settings
from app.infrastructure.persistence.recent_imports import SqlAlchemyRecentImportUnitOfWork
from app.infrastructure.platforms.instagram.mock_content import MockInstagramContentProvider
from app.infrastructure.platforms.instagram.oauth import InstagramOAuthConfig
from app.infrastructure.platforms.instagram.recent_import import InstagramRecentImportProvider
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.social.application.recent_import import RecentContentImport
from app.social.application.recent_import_dtos import ImportPolicy


def build_recent_import() -> RecentContentImport:
    settings = get_settings()
    if settings.instagram_integration_mode == "real" and not settings.instagram_contract_verified:
        raise ValueError("Content import is unavailable")
    assert settings.token_vault_master_key is not None
    return RecentContentImport(
        PostgresEncryptedTokenVault(settings.token_vault_master_key.get_secret_value()),
        MockInstagramContentProvider()
        if settings.instagram_integration_mode == "mock"
        else InstagramRecentImportProvider(InstagramOAuthConfig.from_settings(settings)),
        SqlAlchemyRecentImportUnitOfWork(),
        basic_scope="instagram_business_basic",
        require_durable_credential=settings.instagram_integration_mode == "real",
        insights_scope="instagram_business_manage_insights",
        policy=ImportPolicy(
            max_items=settings.content_import_max_items,
            max_pages=settings.content_import_max_pages,
            page_size=settings.content_import_page_size,
        ),
    )
