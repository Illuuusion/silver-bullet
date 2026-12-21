"""Real PostgreSQL, synthetic HTTP: diagnostic cannot mutate or activate the pilot."""

import base64
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text, update

from app.config import Settings, get_settings
from app.creators.models import Creator
from app.dev.instagram_credential_upgrade import run
from app.identity.models import User
from app.infrastructure import database
from app.infrastructure.persistence.runtime_state import VaultSecret
from app.infrastructure.platforms.instagram import credential_diagnostic
from app.social.models import SocialAccount, SocialConnection, SocialConnectionStatus
from test_instagram_auth_integration import authorization, persistence
from test_instagram_credential_diagnostic import INSIGHTS, MEDIA, PROFILE, TOKEN
from test_instagram_oauth_adapter import FakeInstagramHttpClient
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize(
    "outcome",
    [
        "success",
        "invalid_exchange",
        "changed_generation",
        "changed_owner",
        "deactivated_owner",
        "no_media",
        "empty_insights",
        "permission_denied",
        "unknown_connection",
        "wrong_namespace",
        "wrong_provider",
        "ownership_mismatch",
        "multiple_pending",
    ],
)
async def test_encrypted_pending_credential_unchanged_and_stale_diagnostic_fails(
    isolated_migration_db: MigrationDatabase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: str,
) -> None:
    db = isolated_migration_db
    previous_env_file = Settings.model_config.get("env_file")
    store = persistence(db)
    result, account = authorization(subject="111", resource="222")
    identity = replace(result.identity, issuer="test-app-id")
    await store.complete(
        replace(result, identity=identity),
        replace(account, identity=identity),
        signup_enabled=True,
        previous_session="",
    )
    async with db.sessions() as session:
        row = await session.scalar(select(SocialConnection))
        assert row is not None and row.access_token_secret_ref is not None
        connection_id, reference, generation = (
            row.id,
            row.access_token_secret_ref,
            row.authorization_generation,
        )
        ciphertext = await session.scalar(select(VaultSecret.ciphertext))
    target_id = connection_id
    if outcome == "unknown_connection":
        target_id = uuid4()
    if outcome in {"wrong_namespace", "wrong_provider", "ownership_mismatch", "multiple_pending"}:
        async with db.sessions() as session:
            if outcome == "wrong_provider":
                # Only this disposable migration database is modified to model corrupt
                # provider data that the production schema already prevents.
                await session.execute(text(
                    "ALTER TABLE social_connections DROP CONSTRAINT "
                    "ck_social_connections_social_connection_provider"
                ))
                await session.execute(text(
                    "ALTER TABLE social_connections DROP CONSTRAINT connection_owned_account"
                ))
                await session.execute(text(
                    "UPDATE social_connections SET provider = 'other' WHERE id = :id"
                ), {"id": connection_id})
            elif outcome == "wrong_namespace":
                await session.execute(
                    update(SocialConnection).where(SocialConnection.id == connection_id)
                    .values(provider_issuer="different-app")
                )
            elif outcome == "ownership_mismatch":
                new_owner = User(status="active")
                session.add(new_owner)
                await session.flush()
                await session.execute(update(Creator).values(owner_user_id=new_owner.id))
            else:
                selected = await session.get(SocialConnection, connection_id)
                assert selected is not None
                other_account = SocialAccount(
                    creator_id=selected.creator_id, platform="instagram",
                    external_account_id="other-resource", raw_payload={},
                    fetched_at=datetime.now(UTC),
                )
                session.add(other_account)
                await session.flush()
                session.add(SocialConnection(
                    creator_id=selected.creator_id, social_account_id=other_account.id,
                    provider="instagram", status=SocialConnectionStatus.PENDING,
                    provider_issuer="test-app-id", provider_subject_id="other-subject",
                ))
            await session.commit()
    variables = {
        "RUN_REAL_INSTAGRAM_UPGRADE_DIAGNOSTIC": "1",
        "APP_DATABASE_URL": db.url,
        "APP_TOKEN_VAULT_MASTER_KEY": base64.urlsafe_b64encode(b"x" * 32).decode(),
        "APP_INSTAGRAM_APP_ID": "test-app-id",
        "APP_INSTAGRAM_APP_SECRET": "test-app-secret",
        "APP_INSTAGRAM_AUTHORIZATION_URL": "https://www.instagram.com/oauth/authorize",
        "APP_INSTAGRAM_REDIRECT_URI": "https://app.test/connect/instagram/callback",
        "APP_WEB_ORIGIN": "https://app.test",
        "APP_ENVIRONMENT": "development",
        "APP_INSTAGRAM_INTEGRATION_MODE": "real",
        "APP_INSTAGRAM_AUTH_ENABLED": "true",
        "APP_INSTAGRAM_AUTH_SIGNUP_ENABLED": "false",
        "APP_INSTAGRAM_LOGIN_SUBJECT_VERIFIED": "true",
        "APP_INSTAGRAM_CONTRACT_VERIFIED": "false",
        "APP_INSTAGRAM_EXPERIMENTAL_CONTRACT_PROBE_ENABLED": "false",
        "APP_INSTAGRAM_IDENTITY_PROBE_ENABLED": "false",
    }
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(database, "SessionLocal", db.sessions)

    async def close_test_database() -> None:
        pass  # the isolated fixture owns disposal

    monkeypatch.setattr(database, "close_database", close_test_database)
    original = credential_diagnostic.InstagramCredentialDiagnostic

    class Diagnostic(original):
        def __init__(self, config: credential_diagnostic.InstagramOAuthConfig) -> None:
            exchange = TOKEN if outcome != "invalid_exchange" else {}
            media: dict[str, object] = MEDIA if outcome != "no_media" else {"data": []}
            insights: dict[str, object] | Exception = (
                credential_diagnostic.InstagramOAuthAdapterError(
                    "authentication_or_permission_failure", status_code=403
                )
                if outcome == "permission_denied"
                else {"data": []}
                if outcome == "empty_insights"
                else INSIGHTS
            )
            super().__init__(
                config, FakeInstagramHttpClient([PROFILE, exchange, PROFILE, media, insights])
            )

        async def inspect(self, short_token: str, *, expected_subject: str, expected_resource: str):
            evidence = await super().inspect(
                short_token, expected_subject=expected_subject, expected_resource=expected_resource
            )
            if outcome == "changed_generation":
                async with db.sessions() as session:
                    await session.execute(
                        update(SocialConnection)
                        .where(SocialConnection.id == connection_id)
                        .values(authorization_generation=generation + 1)
                    )
                    await session.commit()
            if outcome == "changed_owner":
                async with db.sessions() as session:
                    new_owner = User(status="active")
                    session.add(new_owner)
                    await session.flush()
                    await session.execute(update(Creator).values(owner_user_id=new_owner.id))
                    await session.commit()
            if outcome == "deactivated_owner":
                async with db.sessions() as session:
                    await session.execute(update(User).values(status="disabled"))
                    await session.commit()
            return evidence

    monkeypatch.setattr(credential_diagnostic, "InstagramCredentialDiagnostic", Diagnostic)
    try:
        exit_code = await run(target_id)
        rejected = outcome in {
            "unknown_connection", "wrong_namespace", "wrong_provider", "ownership_mismatch"
        }
        successful = outcome in {"success", "multiple_pending"}
        assert exit_code == (2 if rejected else 0 if successful else 1)
        output = capsys.readouterr().out
        if rejected:
            assert "explicit owned pending Instagram connection unavailable" in output
        else:
            assert (
                '"diagnostic_succeeded": true' in output
                if successful else '"diagnostic_succeeded": false' in output
            )
        assert str(target_id) not in output and str(connection_id) not in output
        assert "test-only-token" not in output and "test-app-secret" not in output
        async with db.sessions() as session:
            if outcome == "wrong_provider":
                # ORM cannot materialize the intentionally invalid provider enum.
                assert await session.scalar(select(VaultSecret.ciphertext)) == ciphertext
                return
            row = await session.get(SocialConnection, connection_id)
            assert row is not None and row.status == SocialConnectionStatus.PENDING
            assert row.access_token_secret_ref == reference
            assert row.authorization_generation == generation + (outcome == "changed_generation")
            assert await session.scalar(select(func.count()).select_from(VaultSecret)) == 1
            assert await session.scalar(select(VaultSecret.ciphertext)) == ciphertext
            assert await session.scalar(select(VaultSecret.deleted_at)) is None
    finally:
        Settings.model_config["env_file"] = previous_env_file
        get_settings.cache_clear()
