"""Production composition; credentials never enter activity arguments/results."""

from temporalio import activity

from app.config import get_settings
from app.infrastructure.persistence.credential_refresh import CredentialRefresh
from app.infrastructure.platforms.instagram.credential_upgrade import (
    InstagramCredentialUpgradeProvider,
)
from app.infrastructure.platforms.instagram.oauth import InstagramOAuthConfig
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.workflows.credential_refresh import CredentialRefreshInput, CredentialRefreshResult


class CredentialRefreshActivities:
    @activity.defn(name="refresh_instagram_credential")
    async def refresh(self, data: CredentialRefreshInput) -> CredentialRefreshResult:
        try:
            settings = get_settings()
            if (
                not settings.instagram_refresh_enabled
                or settings.instagram_integration_mode != "real"
                or not settings.instagram_contract_verified
                or not settings.instagram_login_subject_verified
                or settings.token_vault_master_key is None
            ):
                return CredentialRefreshResult("maintenance_retry", 6 * 3600)
            return await CredentialRefresh(
                PostgresEncryptedTokenVault(settings.token_vault_master_key.get_secret_value()),
                InstagramCredentialUpgradeProvider(InstagramOAuthConfig.from_settings(settings)),
            ).run(data)
        except Exception:
            return CredentialRefreshResult("maintenance_retry", 6 * 3600)
