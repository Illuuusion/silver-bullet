"""New disposable database only: no provider calls or real tester sessions."""

import asyncio

import pytest
from sqlalchemy import select, text

from app.creators.models import Creator
from app.identity.contracts import AuthenticationFailed
from app.infrastructure.persistence.creator_drafts import CreatorDrafts, SaveDraft
from app.infrastructure.persistence.pilot_access import PilotAccess
from app.infrastructure.pilot_ideas import PreparePilotIdea
from app.infrastructure.pilot_insights import ReadPilotInsights
from app.social.models import SocialAccount, SocialPlatform
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_single_invitation_no_fixtures_and_normal_redemption(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    access = PilotAccess(db.sessions)
    results = await asyncio.gather(
        access.provision_real("tester"), access.provision_real("other"), return_exceptions=True
    )
    assert sum(isinstance(result, ValueError) for result in results) == 1
    async with db.sessions() as session:
        assert await session.scalar(text("SELECT count(*) FROM users")) == 1
        for table in (
            "social_accounts",
            "content_items",
            "content_briefs",
            "decisions",
            "user_sessions",
        ):
            assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 0
        handle = await session.scalar(text("SELECT handle FROM pilot_access"))
    invitation = next(result for result in results if isinstance(result, str))
    principal, login_code = await access.authenticate(handle, invitation, redeem=True)
    assert login_code and principal.session.user_id
    with pytest.raises(AuthenticationFailed):
        await access.authenticate(handle, invitation, redeem=True)
    await access.revoke(handle, disable=True)
    with pytest.raises(AuthenticationFailed):
        await access.authenticate(handle, login_code, redeem=False)


async def test_explicit_neutral_decision_brief_save_and_owned_insights(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from datetime import UTC, datetime

    db = isolated_migration_db
    await PilotAccess(db.sessions).provision_real("tester")
    async with db.sessions.begin() as session:
        creator = await session.scalar(select(Creator))
        assert creator
        account = SocialAccount(
            creator_id=creator.id,
            platform=SocialPlatform.INSTAGRAM,
            external_account_id="synthetic-negative-path-only",
            raw_payload={},
            fetched_at=datetime.now(UTC),
        )
        session.add(account)
        await session.flush()
        creator_id, account_id = creator.id, account.id
    ideas = PreparePilotIdea(db.sessions)
    await ideas.execute(creator_id, account_id)
    await ideas.execute(creator_id, account_id)
    async with db.sessions() as session:
        assert await session.scalar(text("SELECT count(*) FROM decisions")) == 1
        decision = await session.scalar(text("SELECT decision_id FROM decisions"))
    drafts = CreatorDrafts(db.sessions)
    draft = await drafts.use(creator_id, account_id, decision)
    saved = await drafts.save(
        creator_id,
        account_id,
        draft.id,
        SaveDraft(
            version=draft.version,
            objective="Teach",
            concept="Owner-authored test",
            hook="Start",
            intended_content_format="Short video",
        ),
    )
    assert saved.version == 2
    assert (await drafts.get(creator_id, account_id, draft.id)).concept == "Owner-authored test"
    assert await ReadPilotInsights(db.sessions).execute(creator_id, account_id) == ()


async def test_operator_retires_local_ciphertext_and_fences_generation(
    isolated_migration_db: MigrationDatabase,
) -> None:
    from datetime import UTC, datetime

    from app.infrastructure.persistence.runtime_state import VaultSecret
    from app.infrastructure.token_vault import PostgresEncryptedTokenVault
    from app.operations.real_pilot import retire_connections
    from app.social.models import SocialConnection, SocialConnectionStatus

    db = isolated_migration_db
    await PilotAccess(db.sessions).provision_real("tester")
    vault = PostgresEncryptedTokenVault("c3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3M=", db.sessions)
    reference = await vault.store("synthetic-credential-no-provider")
    async with db.sessions.begin() as session:
        creator = await session.scalar(select(Creator.id))
        assert creator
        account = SocialAccount(
            creator_id=creator,
            platform=SocialPlatform.INSTAGRAM,
            external_account_id="synthetic-operator",
            raw_payload={},
            fetched_at=datetime.now(UTC),
        )
        session.add(account)
        await session.flush()
        session.add(
            SocialConnection(
                creator_id=creator,
                social_account_id=account.id,
                provider=SocialPlatform.INSTAGRAM,
                provider_issuer="synthetic-app",
                provider_subject_id="synthetic-subject",
                status=SocialConnectionStatus.ACTIVE,
                access_token_secret_ref=reference,
                authorization_generation=1,
                granted_scopes=[],
            )
        )
    await retire_connections(revoke_user=False, sessions=db.sessions)
    async with db.sessions() as session:
        connection = await session.scalar(select(SocialConnection))
        assert connection and connection.status == SocialConnectionStatus.DISCONNECTED
        assert connection.authorization_generation == 2
        assert connection.access_token_secret_ref is None
        secret = await session.scalar(select(VaultSecret))
        assert secret and secret.deleted_at and secret.ciphertext == b""
    assert await vault.retrieve(reference) is None
    await retire_connections(revoke_user=True, sessions=db.sessions)
    async with db.sessions() as session:
        assert await session.scalar(text("SELECT status FROM users")) == "disabled"
