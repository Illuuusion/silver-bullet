"""Pilot mail delivery using the existing encrypted vault and leased PostgreSQL outbox.

Only opaque references enter the outbox. This is a single provider call, not a
Temporal business workflow; no proof is serialized into workflow history.
"""

import asyncio
import json
import logging
from dataclasses import asdict, dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.identity import models as m
from app.identity.email import EmailPolicy, EmailSender, SignInMail
from app.identity.security import EMAIL_ISSUER, aware_now
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.identity import SqlAlchemyIdentityUnitOfWork
from app.infrastructure.persistence.runtime_state import OutboxEvent, VaultSecret
from app.infrastructure.token_vault import PostgresEncryptedTokenVault

MAIL_REQUESTED = "identity.sign_in_mail.requested"
MAX_ATTEMPTS = 3
logger = logging.getLogger(__name__)


class TransactionalSignInMailQueue:
    def __init__(
        self, uow: SqlAlchemyIdentityUnitOfWork, vault: PostgresEncryptedTokenVault | None
    ) -> None:
        self.uow, self.vault = uow, vault

    async def enqueue(self, challenge_id: UUID, mail: SignInMail) -> None:
        session = self.uow.session
        if session is None:
            raise RuntimeError("Mail intent requires the challenge transaction")
        if self.vault is None:
            raise RuntimeError("Mail intent requires the configured runtime vault key")
        reference = await self.vault.store_in_session(session, json.dumps(asdict(mail)))
        session.add(
            OutboxEvent(
                event_type=MAIL_REQUESTED,
                aggregate_id=challenge_id,
                payload={"mail_reference": reference},
                deduplication_key=str(challenge_id),
            )
        )
        await session.flush()


@dataclass(frozen=True)
class MailClaim:
    event_id: UUID
    claim_token: UUID
    reference: str


class SignInMailDispatcher:
    def __init__(
        self,
        sender: EmailSender,
        vault: PostgresEncryptedTokenVault,
        policy: EmailPolicy,
        sessions: async_sessionmaker[AsyncSession] = SessionLocal,
    ) -> None:
        self.sender, self.vault, self.policy, self.sessions = sender, vault, policy, sessions

    @staticmethod
    async def _finish(session: AsyncSession, event: OutboxEvent) -> None:
        event.dispatched_at = aware_now()
        event.claimed_until = None
        event.claim_token = None
        # Erase encrypted message material as well as marking it deleted.
        reference = UUID(str(event.payload["mail_reference"]))
        row = await session.get(VaultSecret, reference)
        if row is not None:
            row.ciphertext, row.nonce, row.deleted_at = b"", b"", aware_now()

    async def _claim(self) -> MailClaim | bool | None:
        now = aware_now()
        async with self.sessions.begin() as session:
            event = await session.scalar(
                select(OutboxEvent)
                .where(
                    OutboxEvent.event_type == MAIL_REQUESTED,
                    OutboxEvent.dispatched_at.is_(None),
                    # available_at is stamped by PostgreSQL. Compare on that clock;
                    # a host clock behind the database must not hide committed mail.
                    OutboxEvent.available_at <= func.clock_timestamp(),
                    or_(OutboxEvent.claimed_until.is_(None), OutboxEvent.claimed_until <= now),
                )
                .order_by(OutboxEvent.created_at)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if event is None:
                return None
            challenge = await session.get(m.LoginChallenge, event.aggregate_id)
            user = None
            if challenge is not None:
                user = await session.scalar(
                    select(m.User)
                    .join(m.AuthIdentity, m.AuthIdentity.user_id == m.User.id)
                    .where(
                        m.AuthIdentity.provider == "email",
                        m.AuthIdentity.issuer == EMAIL_ISSUER,
                        m.AuthIdentity.subject == challenge.subject,
                    )
                )
            if (
                challenge is None
                or challenge.consumed_at is not None
                or challenge.expires_at <= now
                or challenge.subject not in self.policy.allowlist
                or (user is not None and user.status != "active")
                or event.attempt_count >= MAX_ATTEMPTS
            ):
                await self._finish(session, event)
                return True
            event.attempt_count += 1
            claim_token = uuid4()
            event.claim_token = claim_token
            event.claimed_until = now + timedelta(seconds=30)
            return MailClaim(event.id, claim_token, str(event.payload["mail_reference"]))

    async def dispatch_once(self) -> bool:
        claim = await self._claim()
        if not isinstance(claim, MailClaim):
            return claim is True
        failed = False
        try:
            secret = await self.vault.retrieve(claim.reference)
            if secret is None:
                raise ValueError("Mail material unavailable")
            mail = SignInMail(**json.loads(secret))
            # All sessions used to claim/retrieve are closed before provider I/O.
            await asyncio.wait_for(self.sender.send(mail), timeout=15)
        except Exception:
            # No exception text/traceback, recipient or URL can enter logs/state.
            logger.warning("auth_mail_dispatch_failed")
            failed = True
        async with self.sessions.begin() as session:
            event = await session.scalar(
                select(OutboxEvent)
                .where(
                    OutboxEvent.id == claim.event_id,
                    OutboxEvent.claim_token == claim.claim_token,
                )
                .with_for_update()
            )
            if event is not None:
                if not failed or event.attempt_count >= MAX_ATTEMPTS:
                    await self._finish(session, event)
                else:
                    # Anchor retry availability to the same clock as initial/due mail.
                    await session.execute(
                        update(OutboxEvent)
                        .where(OutboxEvent.id == event.id)
                        .values(
                            last_error="mail_unavailable",
                            available_at=func.clock_timestamp()
                            + timedelta(seconds=5 * event.attempt_count),
                            claimed_until=None,
                            claim_token=None,
                        )
                    )
        return True

    async def run(self) -> None:
        while True:
            try:
                worked = await self.dispatch_once()
            except Exception:
                logger.warning("auth_mail_dispatch_unavailable")
                worked = False
            await asyncio.sleep(0 if worked else 1)
