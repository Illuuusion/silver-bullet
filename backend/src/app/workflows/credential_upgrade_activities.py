"""Worker composition keeps credentials out of Temporal arguments and results."""

from temporalio import activity

from app.config import get_settings
from app.infrastructure.persistence.credential_upgrade import CredentialUpgrade
from app.infrastructure.platforms.instagram.credential_upgrade import (
    InstagramCredentialUpgradeProvider,
)
from app.infrastructure.platforms.instagram.oauth import (
    InstagramOAuthConfig,
)
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.workflows.credential_upgrade import CredentialUpgradeInput


class CredentialUpgradeActivities:
    @activity.defn(name="upgrade_instagram_credential")
    async def upgrade(self, data: CredentialUpgradeInput) -> str:
        settings = get_settings()
        if (
            settings.instagram_integration_mode != "real"
            or not settings.instagram_contract_verified
            or not settings.instagram_login_subject_verified
            or settings.token_vault_master_key is None
        ):
            return "upgrade_retry"
        return await CredentialUpgrade(
            PostgresEncryptedTokenVault(settings.token_vault_master_key.get_secret_value()),
            InstagramCredentialUpgradeProvider(InstagramOAuthConfig.from_settings(settings)),
        ).run(data)
