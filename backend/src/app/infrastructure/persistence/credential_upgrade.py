"""Short claim, bounded HTTP, then fenced atomic encrypted replacement."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.creators.models import Creator
from app.identity.models import AuthIdentity, User
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.runtime_state import VaultSecret
from app.infrastructure.platforms.instagram.credential_upgrade import (
    InstagramCredentialUpgradeProvider,
)
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.social.models import (
    CredentialUpgradeState,
    SocialAccount,
    SocialConnection,
    SocialConnectionStatus,
)
from app.workflows.credential_upgrade import CredentialUpgradeInput


@dataclass(frozen=True)
class UpgradeClaim:
    attempt_id: UUID
    reference: str = field(repr=False)
    subject: str = field(repr=False)
    issuer: str = field(repr=False)
    resource: str = field(repr=False)
    account_id: UUID
    creator_id: UUID


class CredentialUpgrade:
    def __init__(
        self,
        vault: PostgresEncryptedTokenVault,
        provider: InstagramCredentialUpgradeProvider,
        sessions: async_sessionmaker[AsyncSession] = SessionLocal,
    ) -> None:
        self.vault, self.provider, self.sessions = vault, provider, sessions

    async def run(self, data: CredentialUpgradeInput) -> str:
        claim: UpgradeClaim | None = None
        try:
            claimed = await self._claim(data)
            if isinstance(claimed, str):
                return claimed
            claim = claimed
            token = await self.vault.retrieve(claim.reference)
            if token is None:
                return await self._failure(data, claim)
            verified = await self.provider.upgrade(
                token, subject=claim.subject, resource=claim.resource, issuer=claim.issuer
            )
            del token
            async with self.sessions() as session:
                row = await self._locked(session, data)
                if row is None or not self._same(row, claim, data):
                    return "superseded"
                account = await session.scalar(
                    select(SocialAccount)
                    .where(SocialAccount.id == claim.account_id)
                    .with_for_update()
                )
                if (
                    account is None
                    or account.external_account_id != claim.resource
                    or account.creator_id != claim.creator_id
                    or account.platform != row.provider
                ):
                    return "superseded"
                now = await session.scalar(text("SELECT clock_timestamp()"))
                assert isinstance(now, datetime)
                old = await session.get(VaultSecret, UUID(claim.reference), with_for_update=True)
                if old is None or old.deleted_at is not None:
                    return "superseded"
                reference = await self.vault.store_in_session(session, verified.access_token)
                # All activation metadata and retirement are in this one transaction.
                row.access_token_secret_ref = reference
                row.access_token_expires_at = now + timedelta(seconds=verified.expires_in)
                row.credential_kind = "long_lived"
                row.credential_issued_at = now
                row.last_refresh_at = now
                # Preserve explicit login grant evidence, including partial grants.
                # When absent, the attested app contract supplies capability readiness;
                # actual content permissions are checked only when import exercises them.
                if not row.granted_scopes:
                    row.granted_scopes = list(verified.contract_scopes)
                row.authorization_generation += 1
                row.status = SocialConnectionStatus.ACTIVE
                row.credential_upgrade_state = None
                row.upgrade_attempt_id = None
                row.upgrade_started_at = None
                old.deleted_at = now
                await session.commit()
            return "active"
        except Exception:
            # Never propagate database operands, provider bodies or exception chains.
            if claim is not None:
                try:
                    return await self._failure(data, claim)
                except Exception:
                    pass
            return "upgrade_retry"

    async def _locked(
        self, session: AsyncSession, data: CredentialUpgradeInput
    ) -> SocialConnection | None:
        # Same lock order as browser login/reconnect: owner -> creator -> connection.
        owner = await session.scalar(select(User).where(User.id == data.owner_id).with_for_update())
        creator_id = await session.scalar(
            select(SocialConnection.creator_id).where(SocialConnection.id == data.connection_id)
        )
        creator = await session.scalar(
            select(Creator).where(Creator.id == creator_id).with_for_update()
        )
        row = await session.scalar(
            select(SocialConnection)
            .where(SocialConnection.id == data.connection_id)
            .with_for_update()
        )
        if (
            owner is None
            or owner.status != "active"
            or creator is None
            or creator.owner_user_id != data.owner_id
            or row is None
            or row.creator_id != creator.id
            or row.provider.value != "instagram"
        ):
            return None
        identity = await session.scalar(
            select(AuthIdentity.id)
            .where(
                AuthIdentity.user_id == data.owner_id,
                AuthIdentity.provider == "instagram",
                AuthIdentity.issuer == row.provider_issuer,
                AuthIdentity.subject == row.provider_subject_id,
            )
            .with_for_update()
        )
        return row if identity is not None else None

    async def _claim(self, data: CredentialUpgradeInput) -> UpgradeClaim | str:
        async with self.sessions() as session:
            row = await self._locked(session, data)
            if row is None:
                return "superseded"
            if row.status == SocialConnectionStatus.ACTIVE:
                return "active" if row.credential_kind == "long_lived" else "superseded"
            if (
                row.authorization_generation != data.generation
                or row.status != SocialConnectionStatus.PENDING
                or not row.access_token_secret_ref
                or not row.provider_subject_id
                or not row.provider_issuer
            ):
                return "superseded"
            if row.credential_upgrade_state == CredentialUpgradeState.RECONNECT:
                return "reconnect_required"
            now = await session.scalar(text("SELECT clock_timestamp()"))
            assert isinstance(now, datetime)
            if (
                row.upgrade_attempt_id
                and row.upgrade_started_at
                and now < row.upgrade_started_at + timedelta(seconds=90)
            ):
                return "upgrading"
            secret = await session.get(VaultSecret, UUID(row.access_token_secret_ref))
            if secret is None or secret.deleted_at is not None or self._expired(row, secret, now):
                row.credential_upgrade_state = CredentialUpgradeState.RECONNECT
                row.upgrade_attempt_id = None
                await session.commit()
                return "reconnect_required"
            account = await session.scalar(
                select(SocialAccount)
                .where(SocialAccount.id == row.social_account_id)
                .with_for_update()
            )
            if (
                account is None
                or account.creator_id != row.creator_id
                or account.platform != row.provider
            ):
                return "superseded"
            attempt = uuid4()
            claim = UpgradeClaim(
                attempt,
                row.access_token_secret_ref,
                row.provider_subject_id,
                row.provider_issuer,
                account.external_account_id,
                account.id,
                row.creator_id,
            )
            row.credential_upgrade_state = CredentialUpgradeState.UPGRADING
            row.upgrade_attempt_id, row.upgrade_started_at = attempt, now
            await session.commit()
            return claim

    @staticmethod
    def _expired(row: SocialConnection, secret: VaultSecret, now: datetime) -> bool:
        deadline = secret.created_at + timedelta(hours=1)
        if row.access_token_expires_at is not None:
            deadline = min(deadline, row.access_token_expires_at)
        return now >= deadline

    @staticmethod
    def _same(row: SocialConnection, claim: UpgradeClaim, data: CredentialUpgradeInput) -> bool:
        return (
            row.status == SocialConnectionStatus.PENDING
            and row.authorization_generation == data.generation
            and row.upgrade_attempt_id == claim.attempt_id
            and row.access_token_secret_ref == claim.reference
            and row.provider_subject_id == claim.subject
            and row.provider_issuer == claim.issuer
            and row.social_account_id == claim.account_id
            and row.creator_id == claim.creator_id
        )

    async def _failure(self, data: CredentialUpgradeInput, claim: UpgradeClaim) -> str:
        async with self.sessions() as session:
            row = await self._locked(session, data)
            if row is None or not self._same(row, claim, data):
                return "superseded"
            now = await session.scalar(text("SELECT clock_timestamp()"))
            assert isinstance(now, datetime)
            secret = await session.get(VaultSecret, UUID(claim.reference))
            expired = (
                secret is None or secret.deleted_at is not None or self._expired(row, secret, now)
            )
            row.credential_upgrade_state = (
                CredentialUpgradeState.RECONNECT if expired else CredentialUpgradeState.RETRY
            )
            row.upgrade_attempt_id = None
            row.upgrade_started_at = None
            await session.commit()
            return "reconnect_required" if expired else "upgrade_retry"
