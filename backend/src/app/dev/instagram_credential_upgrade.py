"""Opt-in, environment-only diagnostic for one preserved isolated pilot account.

No dotenv loading, database writes, activation, refresh, import or token output.
"""

import argparse
import asyncio
import json
import os
from dataclasses import replace
from datetime import timedelta
from uuid import UUID


async def run(connection_id: UUID | None = None) -> int:
    if connection_id is None:
        print("BLOCKED: explicit --connection-id required")
        return 2
    if os.environ.get("RUN_REAL_INSTAGRAM_UPGRADE_DIAGNOSTIC") != "1":
        print("NOT RUN: enable the isolated development diagnostic explicitly")
        return 2
    required = (
        "APP_DATABASE_URL",
        "APP_TOKEN_VAULT_MASTER_KEY",
        "APP_INSTAGRAM_APP_ID",
        "APP_INSTAGRAM_APP_SECRET",
        "APP_INSTAGRAM_AUTHORIZATION_URL",
        "APP_INSTAGRAM_REDIRECT_URI",
        "APP_WEB_ORIGIN",
    )
    if any(not os.environ.get(name) for name in required):
        print(
            "BLOCKED: independent private pilot process configuration unavailable; dotenv disabled"
        )
        return 2

    # Must precede every database/vault/provider import: database module binds Settings.
    from app.config import Settings, get_settings

    Settings.model_config["env_file"] = None
    get_settings.cache_clear()
    try:
        settings = Settings(_env_file=None)  # type: ignore[call-arg]
        if settings.environment != "development" or settings.instagram_integration_mode != "real":
            print("BLOCKED: isolated development real mode required")
            return 2
        from sqlalchemy import select, text

        from app.creators.models import Creator
        from app.identity.models import AuthIdentity, User
        from app.infrastructure.database import SessionLocal, close_database
        from app.infrastructure.persistence.runtime_state import VaultSecret
        from app.infrastructure.platforms.instagram.credential_diagnostic import (
            InstagramCredentialDiagnostic,
        )
        from app.infrastructure.platforms.instagram.oauth import InstagramOAuthConfig
        from app.infrastructure.token_vault import PostgresEncryptedTokenVault
        from app.social.models import SocialAccount, SocialConnection, SocialConnectionStatus

        async def snapshot() -> tuple[object, ...] | None:
            async with SessionLocal() as session:
                rows = (
                    await session.execute(
                        select(
                            SocialConnection.id,
                            SocialConnection.authorization_generation,
                            SocialConnection.access_token_secret_ref,
                            SocialConnection.provider_subject_id,
                            SocialAccount.external_account_id,
                            Creator.owner_user_id,
                            SocialConnection.social_account_id,
                        )
                        .join(Creator, Creator.id == SocialConnection.creator_id)
                        .join(User, User.id == Creator.owner_user_id)
                        .join(SocialAccount, SocialAccount.id == SocialConnection.social_account_id)
                        .join(
                            AuthIdentity,
                            (AuthIdentity.user_id == User.id)
                            & (AuthIdentity.issuer == SocialConnection.provider_issuer)
                            & (AuthIdentity.subject == SocialConnection.provider_subject_id)
                            & (AuthIdentity.provider == "instagram"),
                        )
                        .where(
                            SocialConnection.id == connection_id,
                            SocialConnection.provider == "instagram",
                            SocialConnection.status == SocialConnectionStatus.PENDING,
                            SocialConnection.provider_issuer == settings.instagram_app_id,
                            SocialAccount.creator_id == Creator.id,
                            SocialAccount.platform == SocialConnection.provider,
                            User.status == "active",
                        )
                        .limit(2)
                    )
                ).all()
                return tuple(rows[0]) if len(rows) == 1 else None

        try:
            before = await snapshot()
            if before is None or not isinstance(before[2], str):
                print("BLOCKED: explicit owned pending Instagram connection unavailable")
                return 2
            reference = before[2]
            async with SessionLocal() as session:
                secret = await session.get(VaultSecret, UUID(reference))
                now = await session.scalar(text("SELECT clock_timestamp()"))
                if secret is None or secret.deleted_at is not None:
                    print("BLOCKED: preserved encrypted credential unavailable")
                    return 2
                if now is None or now >= secret.created_at + timedelta(hours=1):
                    print("BLOCKED: short credential age >=1h; fresh normal login required")
                    return 2
            vault = (
                PostgresEncryptedTokenVault(
                    settings.token_vault_master_key.get_secret_value(), SessionLocal
                )
                if settings.token_vault_master_key
                else None
            )
            short_token = await vault.retrieve(reference) if vault else None
            if (
                short_token is None
                or not isinstance(before[3], str)
                or not isinstance(before[4], str)
            ):
                print("BLOCKED: preserved encrypted credential unavailable")
                return 2
            evidence = await InstagramCredentialDiagnostic(
                InstagramOAuthConfig.from_settings(settings)
            ).inspect(short_token, expected_subject=before[3], expected_resource=before[4])
            del short_token
            unchanged = before == await snapshot()
            evidence = replace(
                evidence,
                ownership_generation_unchanged=unchanged,
                diagnostic_succeeded=bool(
                    unchanged
                    and evidence.profile_id_same
                    and evidence.profile_user_id_same
                    and evidence.basic_capability_verified
                    and evidence.insights_capability_verified
                ),
            )
            print(json.dumps(evidence.sanitized(), sort_keys=True))
            return 0 if evidence.diagnostic_succeeded else 1
        finally:
            await close_database()
    except Exception:
        # Do not serialize exception chains: they may carry driver/provider operands.
        print("BLOCKED: diagnostic unavailable; previous credential and connection untouched")
        return 2


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    # Parse without echoing invalid UUID operands into normal sanitized output.
    parser.add_argument("--connection-id", required=True)
    arguments = parser.parse_args()
    try:
        connection_id = UUID(arguments.connection_id)
    except ValueError:
        print("BLOCKED: valid explicit connection required")
        return 2
    return asyncio.run(run(connection_id))


if __name__ == "__main__":
    raise SystemExit(main())
