"""SQLAlchemy identity adapter. Every write flushes; none commits."""

from datetime import datetime
from types import TracebackType
from uuid import UUID

from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.creators.models import Creator
from app.identity import contracts as c
from app.identity import models as m
from app.identity.legal import LegalAcceptance
from app.identity.security import EMAIL_ISSUER
from app.identity.security import digest as secret_digest
from app.infrastructure.database import SessionLocal
from app.social.models import SocialAccount


def user_record(row: m.User) -> c.User:
    return c.User(row.id, c.UserStatus(row.status), row.created_at, row.updated_at)


def identity_record(row: m.AuthIdentity) -> c.AuthIdentity:
    return c.AuthIdentity(
        row.id,
        row.user_id,
        c.IdentityProvider(row.provider),
        row.issuer,
        row.subject,
        row.email_address,
        row.verified_at,
        row.created_at,
    )


def session_record(row: m.UserSession) -> c.UserSession:
    return c.UserSession(
        row.id,
        row.user_id,
        row.secret_digest,
        row.csrf_secret_digest,
        row.created_at,
        row.authenticated_at,
        row.expires_at,
        row.revoked_at,
    )


def challenge_record(row: m.LoginChallenge) -> c.LoginChallenge:
    return c.LoginChallenge(
        row.id,
        c.ChallengePurpose(row.purpose),
        row.subject,
        row.secret_digest,
        row.browser_binding_digest,
        row.user_id,
        row.created_at,
        row.expires_at,
        row.consumed_at,
    )


def creator_record(row: Creator) -> c.OwnedCreator:
    assert row.owner_user_id is not None
    return c.OwnedCreator(row.id, row.owner_user_id, row.display_name)


class SqlAlchemyIdentityRepository:
    def __init__(
        self,
        session: AsyncSession,
        legal_acceptance: LegalAcceptance | None = None,
        *,
        verified_instagram: bool = False,
    ) -> None:
        self.session = session
        self.legal_acceptance = legal_acceptance
        # Only the verified OAuth persistence boundary may create a provisional anchor.
        # It commits a domain-separated, short-lived legal capability, never app access.
        self.verified_instagram = verified_instagram

    async def lock_email(self, subject: str) -> None:
        key = int.from_bytes(bytes.fromhex(secret_digest("email-lock", subject))[:8], signed=True)
        await self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})

    async def lock_challenge_email(self, digest: str) -> None:
        subject = await self.session.scalar(
            select(m.LoginChallenge.subject).where(m.LoginChallenge.secret_digest == digest)
        )
        if subject is not None:
            await self.lock_email(subject)

    async def invalidate_challenges(self, subject: str, binding_digest: str, now: datetime) -> None:
        await self.session.execute(
            update(m.LoginChallenge)
            .where(
                m.LoginChallenge.subject == subject,
                m.LoginChallenge.purpose == "sign_in",
                m.LoginChallenge.browser_binding_digest == binding_digest,
                m.LoginChallenge.consumed_at.is_(None),
            )
            .values(consumed_at=now)
        )
        await self._flush()

    async def get_onboarding(self, user_id: UUID) -> c.Onboarding:
        row = await self.session.scalar(select(Creator).where(Creator.owner_user_id == user_id))
        if row is None:
            raise c.AuthenticationFailed
        return c.Onboarding(row.display_name, row.preferred_language, row.onboarding_completed_at)

    async def save_onboarding(
        self, user_id: UUID, display_name: str, language: str, now: datetime
    ) -> c.Onboarding:
        row = await self.session.scalar(
            select(Creator).where(Creator.owner_user_id == user_id).with_for_update()
        )
        if row is None:
            raise c.AuthenticationFailed
        row.display_name, row.preferred_language = display_name, language
        row.onboarding_completed_at = row.onboarding_completed_at or now
        await self._flush()
        return c.Onboarding(row.display_name, row.preferred_language, row.onboarding_completed_at)

    async def _flush(self) -> None:
        try:
            await self.session.flush()
        except IntegrityError:
            # Raw SQL/parameters must never cross the application boundary.
            raise c.IdentityConflict from None

    async def create_user(self, user: c.User) -> c.User:
        from app.config import get_settings
        from app.infrastructure.persistence.legal import validate_acceptance

        if get_settings().legal_onboarding_enabled and not self.verified_instagram:
            await validate_acceptance(self.session, self.legal_acceptance)
        self.session.add(
            m.User(
                id=user.id,
                status=user.status.value,
                created_at=user.created_at,
                updated_at=user.updated_at,
            )
        )
        await self._flush()
        if get_settings().legal_onboarding_enabled and self.legal_acceptance is not None:
            from app.infrastructure.persistence.legal import accept

            await accept(self.session, user.id, self.legal_acceptance, "email_confirmation")
        return user

    async def get_user(self, user_id: UUID, *, lock: bool = False) -> c.User | None:
        statement = (
            select(m.User).where(m.User.id == user_id).execution_options(populate_existing=True)
        )
        if lock:
            statement = statement.with_for_update()
        row = await self.session.scalar(statement)
        return user_record(row) if row is not None else None

    async def create_identity(self, identity: c.AuthIdentity) -> c.AuthIdentity:
        self.session.add(
            m.AuthIdentity(
                id=identity.id,
                user_id=identity.user_id,
                provider=identity.provider.value,
                issuer=identity.issuer,
                subject=identity.subject,
                email_address=identity.email_address,
                verified_at=identity.verified_at,
                created_at=identity.created_at,
            )
        )
        await self._flush()
        return identity

    async def find_email_identity(self, subject: str) -> c.AuthIdentity | None:
        row = await self.session.scalar(
            select(m.AuthIdentity).where(
                m.AuthIdentity.provider == "email",
                m.AuthIdentity.issuer == EMAIL_ISSUER,
                m.AuthIdentity.subject == subject,
            )
        )
        return identity_record(row) if row is not None else None

    async def create_creator(self, creator: c.OwnedCreator) -> c.OwnedCreator:
        self.session.add(
            Creator(
                id=creator.id,
                owner_user_id=creator.owner_user_id,
                display_name=creator.display_name,
            )
        )
        await self._flush()
        return creator

    async def resolve_owned_creator(self, user_id: UUID) -> c.OwnedCreator | None:
        row = await self.session.scalar(select(Creator).where(Creator.owner_user_id == user_id))
        return creator_record(row) if row is not None else None

    async def account_owned_by_creator(self, creator_id: UUID, account_id: UUID) -> bool:
        return (
            await self.session.scalar(
                select(SocialAccount.id).where(
                    SocialAccount.id == account_id, SocialAccount.creator_id == creator_id
                )
            )
            is not None
        )

    async def create_session(self, session: c.UserSession) -> c.UserSession:
        from app.config import get_settings
        from app.infrastructure.persistence.legal import accept

        if get_settings().legal_onboarding_enabled and self.legal_acceptance is not None:
            await accept(self.session, session.user_id, self.legal_acceptance, "email_confirmation")
        self.session.add(
            m.UserSession(
                id=session.id,
                user_id=session.user_id,
                secret_digest=session.secret_digest,
                csrf_secret_digest=session.csrf_secret_digest,
                created_at=session.created_at,
                authenticated_at=session.authenticated_at,
                expires_at=session.expires_at,
                revoked_at=session.revoked_at,
            )
        )
        await self._flush()
        return session

    async def authenticate(self, digest: str, now: datetime) -> c.AuthenticatedCreator | None:
        row = (
            await self.session.execute(
                select(m.UserSession, m.User, Creator)
                .join(m.User, m.User.id == m.UserSession.user_id)
                .join(Creator, Creator.owner_user_id == m.User.id)
                .where(
                    m.UserSession.secret_digest == digest,
                    m.UserSession.revoked_at.is_(None),
                    m.UserSession.expires_at > now,
                    m.UserSession.authenticated_at <= now,
                    m.User.status == "active",
                )
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if row is None:
            return None
        session, user, creator = row
        return c.AuthenticatedCreator(
            c.AuthenticatedUser(user_record(user), session_record(session)), creator_record(creator)
        )

    async def revoke_session(self, session_id: UUID, user_id: UUID, now: datetime) -> None:
        await self.session.execute(
            update(m.UserSession)
            .where(
                m.UserSession.id == session_id,
                m.UserSession.user_id == user_id,
                m.UserSession.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        await self._flush()

    async def revoke_all(self, user_id: UUID, now: datetime) -> None:
        await self.session.execute(
            update(m.UserSession)
            .where(m.UserSession.user_id == user_id, m.UserSession.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await self._flush()

    async def create_challenge(self, challenge: c.LoginChallenge) -> c.LoginChallenge:
        self.session.add(
            m.LoginChallenge(
                id=challenge.id,
                purpose=challenge.purpose.value,
                subject=challenge.subject,
                secret_digest=challenge.secret_digest,
                browser_binding_digest=challenge.browser_binding_digest,
                user_id=challenge.user_id,
                created_at=challenge.created_at,
                expires_at=challenge.expires_at,
                consumed_at=challenge.consumed_at,
            )
        )
        await self._flush()
        return challenge

    async def consume_challenge(
        self, digest: str, binding_digest: str, now: datetime
    ) -> c.LoginChallenge | None:
        # UPDATE rechecks the predicate after waiting for a concurrent row lock.
        row = await self.session.scalar(
            update(m.LoginChallenge)
            .where(
                m.LoginChallenge.secret_digest == digest,
                m.LoginChallenge.browser_binding_digest == binding_digest,
                m.LoginChallenge.consumed_at.is_(None),
                m.LoginChallenge.expires_at > now,
                m.LoginChallenge.created_at <= now,
            )
            .values(consumed_at=now)
            .returning(m.LoginChallenge)
        )
        await self._flush()
        return challenge_record(row) if row is not None else None


class SqlAlchemyIdentityUnitOfWork:
    def __init__(self, sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self.sessions = sessions
        self.session: AsyncSession | None = None
        self.identities: SqlAlchemyIdentityRepository
        self.legal_acceptance: LegalAcceptance | None = None

    async def __aenter__(self) -> "SqlAlchemyIdentityUnitOfWork":
        self.session = self.sessions()
        self.identities = SqlAlchemyIdentityRepository(self.session, self.legal_acceptance)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self.session is not None:
            await self.session.rollback()
            await self.session.close()
            self.session = None

    async def commit(self) -> None:
        if self.session is None:
            raise RuntimeError("Identity unit of work is not active")
        await self.session.commit()
