"""Atomic account/connection/vault persistence for browser authorization."""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.creators.models import Creator
from app.identity.models import User, UserSession
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.runtime_state import OutboxEvent, VaultSecret
from app.infrastructure.persistence.social_connections import (
    SqlAlchemySocialConnectionRepository,
    connection_record,
)
from app.infrastructure.persistence.social_content import SqlAlchemySocialAccountRepository
from app.infrastructure.token_vault import PostgresEncryptedTokenVault
from app.social.application.account_discovery_dtos import DiscoveredProviderAccount
from app.social.application.browser_connections import BrowserConnectionStatus, ConnectionActor
from app.social.application.connection_dtos import AuthorizationResult
from app.social.application.connection_eligibility import is_verified_connection
from app.social.application.dtos import NormalizedSocialAccount
from app.social.application.errors import OAuthStateError, PersistenceConflictError
from app.social.models import (
    CredentialUpgradeState,
    SocialAccount,
    SocialConnection,
    SocialConnectionStatus,
    SocialPlatform,
)
from app.workflows.credential_upgrade import (
    UPGRADE_REQUESTED,
    CredentialUpgradeInput,
    credential_upgrade_workflow_id,
)


class SqlAlchemyBrowserConnectionPersistence:
    def __init__(
        self,
        vault: PostgresEncryptedTokenVault | None,
        *,
        basic_scope: str,
        insights_scope: str,
        sessions: async_sessionmaker[AsyncSession] = SessionLocal,
    ) -> None:
        self._vault, self._sessions = vault, sessions
        self._basic_scope, self._insights_scope = basic_scope, insights_scope

    async def status(self, actor: ConnectionActor, provider: str) -> BrowserConnectionStatus:
        async with self._sessions() as session:
            connection = await self.current_in_session(session, actor, provider)
            return await self.project_connection(session, connection, provider)

    async def reconcile(
        self, actor: ConnectionActor, provider: str, operation_hash: str
    ) -> dict[str, object]:
        # Read only. A different tab, session or generation can never confirm this operation.
        from dataclasses import asdict

        async with self._sessions() as session:
            current = await session.scalar(
                select(SocialConnection).where(
                    SocialConnection.creator_id == actor.creator_id,
                    SocialConnection.provider == SocialPlatform(provider),
                    SocialConnection.oauth_operation_hash == operation_hash,
                    SocialConnection.oauth_session_id == actor.session_id,
                    *(
                        [SocialConnection.social_account_id == actor.social_account_id]
                        if actor.social_account_id is not None
                        else []
                    ),
                )
            )
            status = await self.project_connection(session, current, provider)
            confirmed = bool(
                current
                and current.oauth_operation_hash == operation_hash
                and current.oauth_session_id == actor.session_id
                and current.oauth_generation == current.authorization_generation
                and status.profile_access
            )
            return {**asdict(status), "operation_confirmed": confirmed}

    async def authorize(
        self,
        actor: ConnectionActor,
        provider: str,
        result: AuthorizationResult,
        account: DiscoveredProviderAccount,
        *,
        expected_connection_id: UUID | None,
        expected_generation: int,
        basic_scope: str,
        insights_scope: str,
        operation_hash: str | None = None,
    ) -> BrowserConnectionStatus:
        async with self._sessions() as session:
            try:
                return await self.authorize_in_session(
                    session,
                    actor,
                    provider,
                    result,
                    account,
                    expected_connection_id=expected_connection_id,
                    expected_generation=expected_generation,
                    operation_hash=operation_hash,
                )
            except IntegrityError:
                raise PersistenceConflictError("Account unavailable") from None

    async def authorize_in_session(
        self,
        session: AsyncSession,
        actor: ConnectionActor,
        provider: str,
        result: AuthorizationResult,
        account: DiscoveredProviderAccount,
        *,
        expected_connection_id: UUID | None,
        expected_generation: int,
        operation_hash: str | None = None,
        commit: bool = True,
        credential_upgrade_required: bool = False,
    ) -> BrowserConnectionStatus:
        if self._vault is None:
            raise PersistenceConflictError("Credential storage unavailable")
        await self._lock_actor(session, actor, provider)
        # Lock principal and account independently, including absent-row collisions.
        lock_names = (
            f"browser-principal:{provider}:{result.identity.issuer}:{result.identity.subject_id}",
            f"browser-account:{provider}:{account.provider_account_id}",
        )
        keys = sorted(
            {
                int.from_bytes(sha256(name.encode()).digest()[:8], "big", signed=True)
                for name in lock_names
            }
        )
        for key in keys:
            await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
        current = (
            await session.scalar(
                select(SocialConnection).where(
                    SocialConnection.id == expected_connection_id,
                    SocialConnection.creator_id == actor.creator_id,
                    SocialConnection.provider == SocialPlatform(provider),
                )
            )
            if expected_connection_id
            else None
        )
        if (current.id if current else None) != expected_connection_id or (
            current.authorization_generation if current else 0
        ) != expected_generation:
            raise OAuthStateError("Authorization has been superseded")
        connections = SqlAlchemySocialConnectionRepository(session)
        existing = await connections.find_by_provider_subject(
            provider, result.identity.subject_id, result.identity.issuer
        )
        if existing is not None and existing.creator_id != actor.creator_id:
            raise PersistenceConflictError("Account unavailable")
        if current is not None and (
            current.provider_subject_id != result.identity.subject_id
            or (
                current.provider_issuer is not None
                and current.provider_issuer != result.identity.issuer
            )
        ):
            raise PersistenceConflictError("Account unavailable")
        accounts = SqlAlchemySocialAccountRepository(session)
        owned_account = await accounts.find_by_provider_identity(
            provider, account.provider_account_id
        )
        if owned_account is not None and owned_account.creator_id != actor.creator_id:
            raise PersistenceConflictError("Account unavailable")
        if owned_account is not None:
            identified = await session.get(SocialAccount, owned_account.id)
            if (
                identified is None
                or identified.identifier_namespace != account.identifier_namespace
            ):
                raise PersistenceConflictError("Account unavailable")
        if current is None and existing is not None:
            if not actor.adding_account:
                raise OAuthStateError("Authorization has been superseded")
            if owned_account is None or existing.social_account_id != owned_account.id:
                raise PersistenceConflictError("Account unavailable")
            # Add is idempotent and cannot silently refresh/replace credentials.
            # Reconnection requires an explicit generation-bound OAuth operation.
            return await self.project_connection(
                session, await session.get(SocialConnection, existing.id), provider
            )
        normalized = NormalizedSocialAccount(
            creator_id=actor.creator_id,
            provider=provider,
            provider_account_id=account.provider_account_id,
            identifier_namespace=account.identifier_namespace,
            handle=account.handle,
            display_name=account.display_name,
            account_type=account.account_type,
            raw_payload=account.raw_payload,
            provider_api_version=account.provider_api_version,
            fetched_at=account.fetched_at,
        )
        if (
            current is not None
            and current.social_account_id is not None
            and (owned_account is None or current.social_account_id != owned_account.id)
        ):
            raise PersistenceConflictError("Account unavailable")
        if owned_account is None:
            owned_account = await accounts.create(normalized)
            # Pre-connection notes retain their identity when the first real
            # account is attached. Never adopt once several accounts exist.
            from sqlalchemy import func, update

            from app.infrastructure.persistence.studio_models import StudioJob, StudioNote

            count = await session.scalar(
                select(func.count())
                .select_from(SocialAccount)
                .where(SocialAccount.creator_id == actor.creator_id)
            )
            if count == 1:
                from app.infrastructure.persistence.legacy_account_scope import (
                    bind_first_account_legacy,
                )

                await bind_first_account_legacy(session, actor.creator_id, owned_account.id)
                await session.execute(
                    update(StudioNote)
                    .where(
                        StudioNote.creator_id == actor.creator_id,
                        StudioNote.social_account_id.is_(None),
                    )
                    .values(social_account_id=owned_account.id)
                )
                await session.execute(
                    update(StudioJob)
                    .where(
                        StudioJob.creator_id == actor.creator_id,
                        StudioJob.social_account_id.is_(None),
                        StudioJob.kind == "script",
                    )
                    .values(social_account_id=owned_account.id)
                )
        else:
            await accounts.update(owned_account.id, normalized)
        # Ordinary login must not replace an already usable durable authorization.
        # All identity/resource/ownership checks above still apply before preservation.
        if (
            credential_upgrade_required
            and current is not None
            and is_verified_connection(
                connection_record(current),
                account_relation_valid=current.social_account_id == owned_account.id,
            )
        ):
            await session.flush()
            projection = await self.project_connection(session, current, provider)
            if commit:
                await session.commit()
            return projection
        # Store and retire in the same transaction as connection/account changes.
        reference = await self._vault.store_in_session(session, result.tokens.access_token)
        now = datetime.now(UTC)
        if current is None:
            current = SocialConnection(
                creator_id=actor.creator_id,
                provider=SocialPlatform(provider),
                provider_subject_id=result.identity.subject_id,
                provider_issuer=result.identity.issuer,
                authorization_generation=1,
            )
            session.add(current)
        else:
            await self._retire(session, current)
            current.authorization_generation += 1
        current.oauth_operation_hash = operation_hash
        current.oauth_session_id = actor.session_id if operation_hash else None
        current.oauth_generation = current.authorization_generation if operation_hash else None
        current.provider_issuer = result.identity.issuer
        current.social_account_id = owned_account.id
        current.status = (
            SocialConnectionStatus.PENDING
            if credential_upgrade_required
            else SocialConnectionStatus.ACTIVE
        )
        current.granted_scopes = list(result.tokens.granted_scopes)
        current.access_token_secret_ref = reference
        current.refresh_token_secret_ref = None
        current.access_token_expires_at = result.tokens.access_token_expires_at
        current.refresh_token_expires_at = None
        current.connected_at = current.connected_at or now
        current.last_refresh_at = now
        current.credential_kind = "short_lived" if credential_upgrade_required else "long_lived"
        current.credential_issued_at = now
        current.credential_upgrade_state = (
            CredentialUpgradeState.REQUIRED if credential_upgrade_required else None
        )
        current.upgrade_attempt_id = None
        current.upgrade_started_at = None
        current.disconnected_at = None
        await session.flush()
        if credential_upgrade_required:
            data = CredentialUpgradeInput(
                connection_id=current.id,
                owner_id=actor.user_id,
                generation=current.authorization_generation,
            )
            session.add(
                OutboxEvent(
                    event_type=UPGRADE_REQUESTED,
                    aggregate_id=current.id,
                    deduplication_key=credential_upgrade_workflow_id(data),
                    payload={
                        "connection_id": str(current.id),
                        "owner_id": str(actor.user_id),
                        "generation": current.authorization_generation,
                    },
                )
            )
            await session.flush()
        projection = await self.project_connection(session, current, provider)
        if commit:
            await session.commit()
        return projection

    async def disconnect(
        self, actor: ConnectionActor, provider: str, connection_id: UUID
    ) -> BrowserConnectionStatus:
        async with self._sessions() as session:
            await self._lock_actor(session, actor, provider)
            connection = await session.scalar(
                select(SocialConnection).where(
                    SocialConnection.id == connection_id,
                    SocialConnection.creator_id == actor.creator_id,
                    SocialConnection.provider == SocialPlatform(provider),
                    *(
                        [SocialConnection.social_account_id == actor.social_account_id]
                        if actor.social_account_id is not None
                        else []
                    ),
                )
            )
            if connection is None:
                raise OAuthStateError("Connection unavailable")
            if connection.status != SocialConnectionStatus.DISCONNECTED:
                await self._retire(session, connection)
                connection.access_token_secret_ref = None
                connection.refresh_token_secret_ref = None
                connection.status = SocialConnectionStatus.DISCONNECTED
                connection.disconnected_at = datetime.now(UTC)
                connection.authorization_generation += 1
            projection = await self.project_connection(session, connection, provider)
            await session.commit()
            return projection

    async def _lock_actor(
        self, session: AsyncSession, actor: ConnectionActor, provider: str
    ) -> None:
        del provider
        # Revalidate after provider HTTP, under locks shared with session revocation.
        now = datetime.now(UTC)
        owner = await session.scalar(select(User).where(User.id == actor.user_id).with_for_update())
        principal = await session.scalar(
            select(UserSession).where(UserSession.id == actor.session_id).with_for_update()
        )
        creator = await session.scalar(
            select(Creator).where(Creator.id == actor.creator_id).with_for_update()
        )
        if (
            owner is None
            or owner.status != "active"
            or principal is None
            or principal.user_id != actor.user_id
            or principal.revoked_at is not None
            or principal.expires_at <= now
            or principal.authenticated_at > now
            or creator is None
            or creator.owner_user_id != actor.user_id
        ):
            raise OAuthStateError("Session unavailable")

    async def current_in_session(
        self, session: AsyncSession, actor: ConnectionActor, provider: str
    ) -> SocialConnection | None:
        rows = list(
            await session.scalars(
                select(SocialConnection)
                .where(
                    SocialConnection.creator_id == actor.creator_id,
                    SocialConnection.provider == SocialPlatform(provider),
                    *(
                        [SocialConnection.social_account_id == actor.social_account_id]
                        if actor.social_account_id is not None
                        else []
                    ),
                )
                .order_by(SocialConnection.created_at, SocialConnection.id)
                .limit(2)
            )
        )
        # No implicit "latest account" in a multi-account Workspace.
        return rows[0] if len(rows) == 1 else None

    async def _retire(self, session: AsyncSession, connection: SocialConnection) -> None:
        for reference in (connection.access_token_secret_ref, connection.refresh_token_secret_ref):
            if reference is not None:
                try:
                    secret_id = UUID(reference)
                except ValueError:
                    continue
                secret = await session.get(VaultSecret, secret_id)
                if secret is not None and secret.deleted_at is None:
                    secret.deleted_at = datetime.now(UTC)

    async def project_connection(
        self, session: AsyncSession, connection: SocialConnection | None, provider: str
    ) -> BrowserConnectionStatus:
        if connection is None:
            return BrowserConnectionStatus(provider=provider)
        account = await session.scalar(
            select(SocialAccount).where(
                SocialAccount.creator_id == connection.creator_id,
                SocialAccount.platform == connection.provider,
                SocialAccount.id == connection.social_account_id,
            )
        )
        usable = is_verified_connection(
            connection_record(connection), account_relation_valid=account is not None
        )
        active = connection.status == SocialConnectionStatus.ACTIVE
        basic = self._basic_scope in connection.granted_scopes
        insights = self._insights_scope in connection.granted_scopes
        reconnect = (
            connection.credential_upgrade_state == CredentialUpgradeState.RECONNECT
            or connection.status
            in {
                SocialConnectionStatus.EXPIRED,
                SocialConnectionStatus.REVOKED,
                SocialConnectionStatus.ERROR,
            }
            or (active and (not usable or not basic))
        )
        state = (
            connection.credential_upgrade_state or "requires_credential_upgrade"
            if connection.status == SocialConnectionStatus.PENDING
            and connection.access_token_secret_ref
            else "reconnect_required"
            if reconnect
            else "permission_incomplete"
            if active and not insights
            else "connected"
            if active
            else "connecting"
            if connection.status == SocialConnectionStatus.PENDING
            else "disconnected"
        )
        return BrowserConnectionStatus(
            provider=provider,
            state=state,
            connection_id=connection.id,
            social_account_id=account.id if account else None,
            username=account.handle if account else None,
            display_name=account.display_name if account else None,
            profile_access=active and not reconnect and basic,
            insights_access=active and not reconnect and insights,
            reconnect_required=reconnect,
            token_expires_at=connection.access_token_expires_at,
            connected_at=connection.connected_at,
            last_authorized_at=connection.last_refresh_at or connection.connected_at,
            authorization_generation=connection.authorization_generation,
        )
