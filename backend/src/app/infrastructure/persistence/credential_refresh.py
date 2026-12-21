"""Refresh under short DB leases, bounded provider work and atomic replacement."""

from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select, text

from app.infrastructure.persistence.credential_upgrade import CredentialUpgrade, UpgradeClaim
from app.infrastructure.persistence.runtime_state import VaultSecret
from app.social.application.credential_lifecycle import (
    CredentialKind,
    CredentialLifetime,
    CredentialRefreshPolicy,
    RefreshState,
)
from app.social.models import SocialAccount, SocialConnection, SocialConnectionStatus
from app.workflows.credential_refresh import CredentialRefreshInput, CredentialRefreshResult

POLICY = CredentialRefreshPolicy(minimum_age=timedelta(hours=24))
LEASE = timedelta(seconds=90)


class CredentialRefresh(CredentialUpgrade):
    # Reuse the established owner -> creator -> connection -> identity lock order.
    async def run(self, data: CredentialRefreshInput) -> CredentialRefreshResult:  # type: ignore[override]
        claim: UpgradeClaim | None = None
        try:
            claimed = await self._claim_refresh(data)
            if isinstance(claimed, CredentialRefreshResult):
                return claimed
            claim = claimed
            token = await self.vault.retrieve(claim.reference)
            if token is None:
                return await self._refresh_failure(data, claim)
            # Recheck authoritative time after vault I/O before issuing the request.
            async with self.sessions() as session:
                row = await self._locked(session, data)  # type: ignore[arg-type]
                now = await session.scalar(text("SELECT clock_timestamp()"))
                assert isinstance(now, datetime)
                if row is None or not self._current(row, claim, data):
                    return CredentialRefreshResult("superseded")
                lifetime = self.lifetime(row)
                eligible = lifetime is not None and POLICY.provider_eligible(lifetime, now=now)
            if not eligible:
                return await self._refresh_failure(data, claim)
            verified = await self.provider.refresh(token, issuer=claim.issuer)
            del token
            async with self.sessions() as session:
                row = await self._locked(session, data)  # type: ignore[arg-type]
                if row is None or not self._current(row, claim, data):
                    return CredentialRefreshResult("superseded")
                account = await session.scalar(
                    select(SocialAccount)
                    .where(SocialAccount.id == claim.account_id)
                    .with_for_update()
                )
                if (
                    account is None
                    or account.creator_id != claim.creator_id
                    or account.external_account_id != claim.resource
                    or account.platform != row.provider
                ):
                    return CredentialRefreshResult("superseded")
                old = await session.get(VaultSecret, UUID(claim.reference), with_for_update=True)
                if old is None or old.deleted_at is not None:
                    return CredentialRefreshResult("superseded")
                reference = await self.vault.store_in_session(session, verified.access_token)
                now = await session.scalar(text("SELECT clock_timestamp()"))
                assert isinstance(now, datetime)
                row.access_token_secret_ref = reference
                row.access_token_expires_at = now + timedelta(seconds=verified.expires_in)
                row.credential_issued_at = row.last_refresh_at = now
                row.authorization_generation += 1
                row.refresh_attempt_id = row.refresh_started_at = row.refresh_failed_at = None
                old.deleted_at = now
                await session.commit()
            return CredentialRefreshResult("refreshed")
        except Exception:
            if claim is not None:
                try:
                    return await self._refresh_failure(data, claim)
                except Exception:
                    pass
            # No raw exception, SQL operands, provider URL or response enters history.
            return CredentialRefreshResult("maintenance_retry", 6 * 3600)

    @staticmethod
    def lifetime(row: SocialConnection) -> CredentialLifetime | None:
        if (
            row.credential_kind != "long_lived"
            or row.credential_issued_at is None
            or row.access_token_expires_at is None
        ):
            return None
        return CredentialLifetime(
            kind=CredentialKind.LONG_LIVED,
            issued_at=row.credential_issued_at,
            expires_at=row.access_token_expires_at,
        )

    @staticmethod
    def _current(row: SocialConnection, claim: UpgradeClaim, data: CredentialRefreshInput) -> bool:
        return (
            row.status == SocialConnectionStatus.ACTIVE
            and row.credential_kind == "long_lived"
            and row.authorization_generation == data.generation
            and row.refresh_attempt_id == claim.attempt_id
            and row.access_token_secret_ref == claim.reference
            and row.provider_subject_id == claim.subject
            and row.provider_issuer == claim.issuer
            and row.social_account_id == claim.account_id
            and row.creator_id == claim.creator_id
        )

    async def _claim_refresh(
        self, data: CredentialRefreshInput
    ) -> UpgradeClaim | CredentialRefreshResult:
        async with self.sessions() as session:
            row = await self._locked(session, data)  # type: ignore[arg-type]
            if (
                row is None
                or row.status != SocialConnectionStatus.ACTIVE
                or row.authorization_generation != data.generation
            ):
                return CredentialRefreshResult("superseded")
            now = await session.scalar(text("SELECT clock_timestamp()"))
            assert isinstance(now, datetime)
            lifetime = self.lifetime(row)
            if lifetime is None:
                return CredentialRefreshResult("reconnect_required")
            if now >= lifetime.expires_at:
                row.status = SocialConnectionStatus.EXPIRED
                row.refresh_attempt_id = row.refresh_started_at = None
                await session.commit()
                return CredentialRefreshResult("reconnect_required")
            plan = POLICY.plan(lifetime, now=now, last_failure_at=row.refresh_failed_at)
            due = plan.next_attempt_at
            if data.provider_age_only:
                due = max(
                    lifetime.issued_at + POLICY.minimum_age,
                    row.refresh_failed_at + POLICY.retry_delay if row.refresh_failed_at else now,
                )
            if not POLICY.provider_eligible(lifetime, now=now) or (due and now < due):
                deadline = max(lifetime.issued_at + POLICY.minimum_age, due or now)
                if deadline >= lifetime.expires_at:
                    return CredentialRefreshResult(
                        "waiting", (lifetime.expires_at - now).total_seconds()
                    )
                return CredentialRefreshResult("waiting", max(1, (deadline - now).total_seconds()))
            if plan.state == RefreshState.RECOVERABLE_FAILURE and due is None:
                return CredentialRefreshResult(
                    "waiting", (lifetime.expires_at - now).total_seconds()
                )
            if (
                row.refresh_attempt_id
                and row.refresh_started_at
                and now < row.refresh_started_at + LEASE
            ):
                return CredentialRefreshResult("refreshing", LEASE.total_seconds())
            if (
                not row.access_token_secret_ref
                or not row.provider_subject_id
                or not row.provider_issuer
            ):
                return CredentialRefreshResult("reconnect_required")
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
                return CredentialRefreshResult("superseded")
            claim = UpgradeClaim(
                uuid4(),
                row.access_token_secret_ref,
                row.provider_subject_id,
                row.provider_issuer,
                account.external_account_id,
                account.id,
                row.creator_id,
            )
            row.refresh_attempt_id, row.refresh_started_at = claim.attempt_id, now
            await session.commit()
            return claim

    async def _refresh_failure(
        self, data: CredentialRefreshInput, claim: UpgradeClaim
    ) -> CredentialRefreshResult:
        async with self.sessions() as session:
            row = await self._locked(session, data)  # type: ignore[arg-type]
            if row is None or not self._current(row, claim, data):
                return CredentialRefreshResult("superseded")
            now = await session.scalar(text("SELECT clock_timestamp()"))
            assert isinstance(now, datetime)
            row.refresh_attempt_id = row.refresh_started_at = None
            row.refresh_failed_at = now
            lifetime = self.lifetime(row)
            secret = await session.get(VaultSecret, UUID(claim.reference), with_for_update=True)
            if secret is None or secret.deleted_at is not None:
                row.status = SocialConnectionStatus.ERROR
                await session.commit()
                return CredentialRefreshResult("reconnect_required")
            if lifetime is None or now >= lifetime.expires_at:
                row.status = SocialConnectionStatus.EXPIRED
                await session.commit()
                return CredentialRefreshResult("reconnect_required")
            await session.commit()
            return CredentialRefreshResult(
                "maintenance_retry",
                min(
                    POLICY.retry_delay.total_seconds(), (lifetime.expires_at - now).total_seconds()
                ),
            )
