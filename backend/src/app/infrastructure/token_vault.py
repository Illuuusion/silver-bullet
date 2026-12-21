"""PostgreSQL-backed AES-GCM token vault shared by API and worker processes."""

import base64
import binascii
import os
from datetime import UTC, datetime
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.runtime_state import VaultSecret

_ALGORITHM = "AES-256-GCM"
_KEY_VERSION = "v1"
_NONCE_BYTES = 12


class TokenVaultConfigurationError(ValueError):
    """Raised when the runtime master key is absent or malformed."""


class PostgresEncryptedTokenVault:
    """Durable vault with opaque UUID references and authenticated encryption at rest."""

    def __init__(
        self, master_key: str, session_factory: async_sessionmaker[AsyncSession] = SessionLocal
    ) -> None:
        try:
            key = base64.urlsafe_b64decode(master_key.encode())
        except (ValueError, binascii.Error) as error:
            raise TokenVaultConfigurationError("Token vault master key is invalid") from error
        if len(key) != 32:
            raise TokenVaultConfigurationError("Token vault master key is invalid")
        self._cipher = AESGCM(key)
        self._session_factory = session_factory

    async def store(self, secret: str) -> str:
        async with self._session_factory() as session:
            reference = await self.store_in_session(session, secret)
            await session.commit()
        return reference

    async def store_in_session(self, session: AsyncSession, secret: str) -> str:
        """Stage encrypted material in a caller-owned transaction."""
        reference = uuid4()
        nonce, ciphertext = self._encrypt(secret)
        session.add(
            VaultSecret(
                id=reference,
                ciphertext=ciphertext,
                nonce=nonce,
                algorithm=_ALGORITHM,
                key_version=_KEY_VERSION,
            )
        )
        await session.flush()
        return str(reference)

    async def replace(self, reference: str, secret: str) -> str:
        secret_id = _secret_id(reference)
        if secret_id is None:
            return await self.store(secret)
        nonce, ciphertext = self._encrypt(secret)
        async with self._session_factory() as session:
            row = await session.get(VaultSecret, secret_id)
            if row is None or row.deleted_at is not None:
                return await self.store(secret)
            row.ciphertext = ciphertext
            row.nonce = nonce
            row.algorithm = _ALGORITHM
            row.key_version = _KEY_VERSION
            await session.commit()
        return str(secret_id)

    async def retrieve(self, reference: str) -> str | None:
        secret_id = _secret_id(reference)
        if secret_id is None:
            return None
        async with self._session_factory() as session:
            row = await session.get(VaultSecret, secret_id)
            if row is None or row.deleted_at is not None:
                return None
            try:
                return self._cipher.decrypt(row.nonce, row.ciphertext, None).decode()
            except (InvalidTag, UnicodeDecodeError, ValueError):
                return None

    async def delete(self, reference: str) -> None:
        secret_id = _secret_id(reference)
        if secret_id is None:
            return
        async with self._session_factory() as session:
            row = await session.get(VaultSecret, secret_id)
            if row is not None and row.deleted_at is None:
                row.deleted_at = datetime.now(UTC)
                await session.commit()

    def _encrypt(self, secret: str) -> tuple[bytes, bytes]:
        nonce = os.urandom(_NONCE_BYTES)
        return nonce, self._cipher.encrypt(nonce, secret.encode(), None)


def _secret_id(reference: str) -> UUID | None:
    try:
        return UUID(reference)
    except ValueError:
        return None
