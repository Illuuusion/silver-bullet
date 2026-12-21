"""One transaction for login ownership, normal session and Stage 16A reconciliation."""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.identity.application import IdentityService
from app.identity.contracts import (
    AuthenticationFailed,
    AuthIdentity,
    IdentityProvider,
)
from app.identity.instagram import InstagramIssuedSession, InstagramSignupNotEnabled
from app.identity.models import AuthIdentity as IdentityRow
from app.identity.models import User
from app.identity.security import digest
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.browser_connections import (
    SqlAlchemyBrowserConnectionPersistence,
)
from app.infrastructure.persistence.identity import SqlAlchemyIdentityRepository
from app.infrastructure.persistence.instagram_legal import restrict_to_legal
from app.infrastructure.persistence.legal import has_current_agreement, lock_release
from app.social.application.account_discovery_dtos import DiscoveredProviderAccount
from app.social.application.browser_connections import ConnectionActor
from app.social.application.connection_dtos import AuthorizationResult
from app.social.application.errors import PersistenceConflictError
from app.social.models import SocialConnection


class SqlAlchemyInstagramLoginPersistence:
    def __init__(
        self,
        connections: SqlAlchemyBrowserConnectionPersistence,
        sessions: async_sessionmaker[AsyncSession] = SessionLocal,
    ) -> None:
        self.connections, self.sessions = connections, sessions

    async def complete(
        self,
        result: AuthorizationResult,
        account: DiscoveredProviderAccount,
        *,
        signup_enabled: bool,
        previous_session: str,
    ) -> InstagramIssuedSession:
        issuer, subject = result.identity.issuer, result.identity.subject_id
        if not issuer or not issuer.strip() or len(issuer) > 255 or not subject.strip():
            raise AuthenticationFailed
        async with self.sessions() as session:
            try:
                # Serialize even absent identities; DB uniqueness remains authoritative.
                key = int.from_bytes(
                    bytes.fromhex(digest("instagram-login-lock", issuer + "\0" + subject))[:8],
                    signed=True,
                )
                await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
                identity = await session.scalar(
                    select(IdentityRow).where(
                        IdentityRow.provider == "instagram",
                        IdentityRow.issuer == issuer,
                        IdentityRow.subject == subject,
                    )
                )
                repository = SqlAlchemyIdentityRepository(session, verified_instagram=True)
                service = IdentityService(repository)
                if identity is None:
                    if not signup_enabled:
                        raise InstagramSignupNotEnabled
                    now = datetime.now(UTC)
                    user = await service.create_user(now)
                    await service.create_owned_creator(user.id, "Creator")
                    await repository.create_identity(
                        AuthIdentity(
                            uuid4(),
                            user.id,
                            IdentityProvider.INSTAGRAM,
                            issuer,
                            subject,
                            None,
                            now,
                            now,
                        )
                    )
                    user_id = user.id
                else:
                    user_id = identity.user_id
                # Same lock order as confirmation/revocation: User -> release -> sessions.
                await session.scalar(select(User.id).where(User.id == user_id).with_for_update())
                legal_required = False
                if get_settings().legal_onboarding_enabled:
                    await lock_release(session)
                    legal_required = not await has_current_agreement(session, user_id)
                issued = await service.issue_session(user_id)
                if legal_required:
                    issued = await restrict_to_legal(session, issued)
                creator = await service.resolve_owned_creator(user_id)
                actor = ConnectionActor(
                    user_id=user_id, session_id=issued.session.id, creator_id=creator.id
                )
                current = await session.scalar(
                    select(SocialConnection).where(
                        SocialConnection.creator_id == creator.id,
                        SocialConnection.provider == "instagram",
                        SocialConnection.provider_issuer == issuer,
                        SocialConnection.provider_subject_id == subject,
                    )
                )
                connection = await self.connections.authorize_in_session(
                    session,
                    actor,
                    "instagram",
                    result,
                    account,
                    expected_connection_id=current.id if current else None,
                    expected_generation=current.authorization_generation if current else 0,
                    commit=False,
                    credential_upgrade_required=True,
                )
                try:
                    previous = await service.authenticate_session(previous_session)
                except AuthenticationFailed:
                    previous = None
                if previous is not None:
                    await service.revoke_current_session(previous)
                await session.commit()
                return InstagramIssuedSession(
                    issued.session, issued.secret, connection.state, legal_required
                )
            except IntegrityError:
                raise PersistenceConflictError("Account unavailable") from None
