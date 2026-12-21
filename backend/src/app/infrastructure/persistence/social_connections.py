from datetime import UTC, datetime
from types import TracebackType
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.database import SessionLocal
from app.social.application.connection_dtos import ConnectionRecord
from app.social.application.connection_eligibility import (
    has_verified_principal,
    is_verified_connection,
)
from app.social.application.connection_ports import SocialConnectionRepository
from app.social.application.errors import (
    PersistenceConflictError,
    UnsupportedCanonicalValueError,
)
from app.social.models import (
    SocialAccount,
    SocialConnection,
    SocialConnectionStatus,
    SocialPlatform,
)


class SqlAlchemySocialConnectionRepository(SocialConnectionRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_by_id(self, connection_id: UUID) -> ConnectionRecord | None:
        connection = await self._session.get(SocialConnection, connection_id)
        return connection_record(connection) if connection is not None else None

    async def find_by_provider_subject(
        self, provider: str, provider_subject_id: str, provider_issuer: str | None = None
    ) -> ConnectionRecord | None:
        statement = select(SocialConnection).where(
            SocialConnection.provider == _platform(provider),
            SocialConnection.provider_subject_id == provider_subject_id,
            SocialConnection.provider_issuer == provider_issuer,
        )
        connection = (await self._session.execute(statement)).scalar_one_or_none()
        return connection_record(connection) if connection is not None else None

    async def find_active_by_social_account(
        self, creator_id: UUID, provider: str, social_account_id: UUID
    ) -> ConnectionRecord | None:
        statement = select(SocialConnection).where(
            SocialConnection.creator_id == creator_id,
            SocialConnection.provider == _platform(provider),
            SocialConnection.social_account_id == social_account_id,
            SocialConnection.status == SocialConnectionStatus.ACTIVE,
        )
        connection = (await self._session.execute(statement)).scalar_one_or_none()
        if connection is None:
            return None
        account = await self._session.get(SocialAccount, social_account_id)
        record = connection_record(connection)
        return (
            record
            if is_verified_connection(
                record,
                account_relation_valid=(
                    account is not None
                    and account.creator_id == creator_id
                    and account.platform.value == provider
                ),
            )
            else None
        )

    async def linked_account_identity(self, connection: ConnectionRecord) -> str | None:
        row = await self._session.scalar(
            select(SocialConnection)
            .where(SocialConnection.id == connection.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None or connection_record(row) != connection:
            raise PersistenceConflictError("Social connection unavailable")
        if row.social_account_id is None:
            return None
        account = await self._session.scalar(
            select(SocialAccount).where(SocialAccount.id == row.social_account_id).with_for_update()
        )
        if (
            account is None
            or account.creator_id != row.creator_id
            or account.platform != row.provider
        ):
            raise PersistenceConflictError("Social connection unavailable")
        return account.external_account_id

    async def create_active(
        self,
        *,
        creator_id: UUID,
        provider: str,
        provider_subject_id: str,
        provider_issuer: str | None = None,
        granted_scopes: tuple[str, ...],
        access_token_secret_ref: str,
        refresh_token_secret_ref: str | None,
        access_token_expires_at: datetime | None,
        refresh_token_expires_at: datetime | None,
    ) -> ConnectionRecord:
        connection = SocialConnection(
            creator_id=creator_id,
            provider=_platform(provider),
            provider_subject_id=provider_subject_id,
            provider_issuer=provider_issuer,
            status=SocialConnectionStatus.ACTIVE,
            granted_scopes=list(granted_scopes),
            access_token_secret_ref=access_token_secret_ref,
            refresh_token_secret_ref=refresh_token_secret_ref,
            access_token_expires_at=access_token_expires_at,
            refresh_token_expires_at=refresh_token_expires_at,
            connected_at=datetime.now(UTC),
        )
        self._session.add(connection)
        await _flush(self._session)
        return connection_record(connection)

    async def activate(
        self,
        connection_id: UUID,
        *,
        granted_scopes: tuple[str, ...],
        access_token_secret_ref: str,
        refresh_token_secret_ref: str | None,
        access_token_expires_at: datetime | None,
        refresh_token_expires_at: datetime | None,
    ) -> ConnectionRecord:
        connection = await self._session.get(SocialConnection, connection_id)
        if connection is None:
            raise PersistenceConflictError("Social connection disappeared during activation")
        connection.status = SocialConnectionStatus.ACTIVE
        connection.authorization_generation += 1
        connection.granted_scopes = list(granted_scopes)
        connection.access_token_secret_ref = access_token_secret_ref
        connection.refresh_token_secret_ref = refresh_token_secret_ref
        connection.access_token_expires_at = access_token_expires_at
        connection.refresh_token_expires_at = refresh_token_expires_at
        connection.connected_at = datetime.now(UTC)
        connection.disconnected_at = None
        await _flush(self._session)
        return connection_record(connection)

    async def link_account(self, connection: ConnectionRecord, social_account_id: UUID) -> None:
        row = await self._session.scalar(
            select(SocialConnection).where(SocialConnection.id == connection.id).with_for_update()
        )
        if (
            row is None
            or not has_verified_principal(connection)
            or row.creator_id != connection.creator_id
            or row.provider.value != connection.provider
            or row.provider_subject_id != connection.provider_subject_id
            or row.provider_issuer != connection.provider_issuer
            or row.authorization_generation != connection.authorization_generation
            or row.status != SocialConnectionStatus.ACTIVE
            or (row.social_account_id is not None and row.social_account_id != social_account_id)
        ):
            raise PersistenceConflictError("Social connection unavailable")
        row.social_account_id = social_account_id
        await _flush(self._session)

    async def disconnect(self, connection_id: UUID) -> ConnectionRecord:
        connection = await self._session.get(SocialConnection, connection_id)
        if connection is None:
            raise PersistenceConflictError("Social connection disappeared during disconnect")
        connection.status = SocialConnectionStatus.DISCONNECTED
        connection.authorization_generation += 1
        connection.disconnected_at = datetime.now(UTC)
        connection.access_token_secret_ref = None
        connection.refresh_token_secret_ref = None
        await _flush(self._session)
        return connection_record(connection)


class SqlAlchemyConnectionUnitOfWork:
    """Owns one explicit SQLAlchemy transaction for a connection lifecycle change."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory
        self._session: AsyncSession | None = None

    async def __aenter__(self) -> "SqlAlchemyConnectionUnitOfWork":
        self._session = self._session_factory()
        self.connections = SqlAlchemySocialConnectionRepository(self._session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is not None:
            await self.rollback()
        if self._session is not None:
            await self._session.close()

    async def commit(self) -> None:
        if self._session is None:
            raise RuntimeError("Unit of work has not been entered")
        try:
            await self._session.commit()
        except IntegrityError as error:
            await self._session.rollback()
            raise PersistenceConflictError(
                "Database constraints rejected the connection lifecycle request"
            ) from error

    async def rollback(self) -> None:
        if self._session is not None:
            await self._session.rollback()


def connection_record(connection: SocialConnection) -> ConnectionRecord:
    return ConnectionRecord(
        id=connection.id,
        creator_id=connection.creator_id,
        provider=connection.provider.value,
        provider_subject_id=connection.provider_subject_id,
        status=connection.status.value,
        granted_scopes=tuple(connection.granted_scopes),
        access_token_secret_ref=connection.access_token_secret_ref,
        refresh_token_secret_ref=connection.refresh_token_secret_ref,
        authorization_generation=connection.authorization_generation,
        provider_issuer=connection.provider_issuer,
        social_account_id=connection.social_account_id,
        access_token_expires_at=connection.access_token_expires_at,
        credential_kind=connection.credential_kind,
        credential_issued_at=connection.credential_issued_at,
    )


async def _flush(session: AsyncSession) -> None:
    try:
        await session.flush()
    except IntegrityError as error:
        raise PersistenceConflictError(
            "Database constraints rejected the connection lifecycle request"
        ) from error


def _platform(value: str) -> SocialPlatform:
    try:
        return SocialPlatform(value)
    except ValueError as error:
        raise UnsupportedCanonicalValueError(f"Unsupported provider: {value}") from error
