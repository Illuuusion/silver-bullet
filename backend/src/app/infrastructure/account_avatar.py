"""Owner-authorized profile images, with private cache and fenced profile repair."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol, cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.content.media_acquisition import ContentMediaAcquisitionError, MediaDownloaderPort
from app.content.media_measurements import StoredObjectMaterializer
from app.identity.contracts import AuthenticatedCreator
from app.infrastructure.database import SessionLocal
from app.infrastructure.media_downloader import HttpxMediaDownloader
from app.infrastructure.persistence.account_center import AccountUnavailable, resolve_account
from app.infrastructure.persistence.social_connections import connection_record
from app.social.application.account_discovery_ports import SocialAccountDiscoveryProvider
from app.social.application.connection_eligibility import is_verified_connection
from app.social.application.connection_ports import TokenVault
from app.social.application.errors import OAuthProviderError
from app.social.models import SocialAccount, SocialConnection

MAX_BYTES = 1_048_576
TYPES = {"image/png", "image/jpeg", "image/webp"}
FRESH_SECONDS = 24 * 60 * 60
RETRY_SECONDS = 5 * 60
STALE_SECONDS = 7 * 24 * 60 * 60
CACHE_FIELD = "_avatar_cache"


class AvatarStorage(StoredObjectMaterializer, Protocol):
    async def put_object(self, key: str, source: Path, content_type: str) -> None: ...


@dataclass(frozen=True)
class AvatarSource:
    account: UUID
    creator: UUID
    resource: str
    namespace: str
    connection: UUID | None
    generation: int | None
    subject: str | None
    issuer: str | None
    secret_ref: str | None
    payload: dict[str, object]


class ReadAccountAvatar:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession] = SessionLocal,
        downloader: MediaDownloaderPort | None = None,
        *,
        provider: SocialAccountDiscoveryProvider | None = None,
        vault: TokenVault | None = None,
        storage: StoredObjectMaterializer | None = None,
    ) -> None:
        self.sessions = sessions
        self.downloader = downloader or HttpxMediaDownloader(max_download_bytes=MAX_BYTES)
        self.provider, self.vault, self.storage = provider, vault, storage
        # Bounded single-flight within each API process; database fences protect
        # against reconnect/disconnect and concurrent processes during HTTP I/O.
        self._locks = [asyncio.Lock() for _ in range(32)]

    async def _source(
        self, session: AsyncSession, principal: AuthenticatedCreator, account_id: UUID
    ) -> AvatarSource | None:
        try:
            await resolve_account(session, principal, account_id)
        except AccountUnavailable:
            return None
        account = await session.get(SocialAccount, account_id)
        if account is None:
            return None
        connection = await session.scalar(
            select(SocialConnection).where(
                SocialConnection.social_account_id == account_id,
                SocialConnection.creator_id == account.creator_id,
                SocialConnection.provider == account.platform,
            )
        )
        eligible = bool(
            connection
            and is_verified_connection(connection_record(connection), account_relation_valid=True)
            and "instagram_business_basic" in connection.granted_scopes
            and account.identifier_namespace == "instagram-graph-user"
        )
        return AvatarSource(
            account.id,
            account.creator_id,
            account.external_account_id,
            account.identifier_namespace,
            connection.id if connection else None,
            connection.authorization_generation if connection else None,
            connection.provider_subject_id if connection else None,
            connection.provider_issuer if connection else None,
            connection.access_token_secret_ref if connection and eligible else None,
            dict(account.raw_payload),
        )

    async def execute(
        self, principal: AuthenticatedCreator, account_id: UUID
    ) -> tuple[bytes, str] | None:
        async with self._locks[account_id.int % len(self._locks)]:
            async with self.sessions() as session:
                source = await self._source(session, principal, account_id)
            if source is None:
                return None
            state = source.payload.get(CACHE_FIELD)
            state = cast(dict[str, object], state) if isinstance(state, dict) else {}
            if get_settings().read_only_enabled:
                # Expiry governs online refresh, not visibility of verified offline bytes.
                return await self._cached(state, source, allow_stale=True)
            cached = await self._cached(state, source)
            if cached and _age(state.get("cached_at")) < FRESH_SECONDS:
                return cached
            if _age(state.get("checked_at")) < RETRY_SECONDS:
                return cached
            try:
                async with asyncio.timeout(12):
                    return await self._refresh(principal, source, cached)
            except TimeoutError:
                return cached

    async def _cached(
        self, state: dict[str, object], source: AvatarSource, *, allow_stale: bool = False
    ) -> tuple[bytes, str] | None:
        if not self.storage or (not allow_stale and _age(state.get("cached_at")) > STALE_SECONDS):
            return None
        key, kind, digest, size = (
            state.get("storage_key"),
            state.get("content_type"),
            state.get("sha256"),
            state.get("byte_size"),
        )
        if (
            not isinstance(key, str)
            or not key.startswith(f"avatars/{source.account}/")
            or not isinstance(kind, str)
            or kind not in TYPES
            or not isinstance(digest, str)
            or type(size) is not int
            or not 0 < size <= MAX_BYTES
            or state.get("source_hash") != _url_hash(source.payload.get("profile_picture_url"))
            or state.get("generation") != source.generation
        ):
            return None
        try:
            with TemporaryDirectory(prefix="account-avatar-") as directory:
                path = Path(directory) / "avatar"
                result = await self.storage.download_to_file(key, path, max_bytes=MAX_BYTES)
                if result.sha256 != digest or result.byte_size != size:
                    return None
                return path.read_bytes(), kind
        except Exception:
            return None

    async def _refresh(
        self,
        principal: AuthenticatedCreator,
        source: AvatarSource,
        cached: tuple[bytes, str] | None,
    ) -> tuple[bytes, str] | None:
        payload = dict(source.payload)
        image = None
        # An uncached, existing URL may still be usable without a profile call.
        if not cached:
            image = await self._download(payload.get("profile_picture_url"))
        outcome = "image_unavailable"
        if image is None and self.provider and self.vault and source.secret_ref:
            token = await self.vault.retrieve(source.secret_ref)
            if token:
                try:
                    profile = await self.provider.discover_account(token)
                except OAuthProviderError:
                    outcome = "profile_unavailable"
                else:
                    if (
                        profile.identity is None
                        or profile.provider_account_id != source.resource
                        or profile.identifier_namespace != source.namespace
                        or profile.identity.subject_id != source.subject
                        or profile.identity.issuer != source.issuer
                    ):
                        return None
                    # Only avatar metadata changes; credentials, account identity,
                    # catalog and existing provider fields remain untouched.
                    payload.pop("profile_picture_url", None)
                    url = profile.raw_payload.get("profile_picture_url")
                    if isinstance(url, str) and url.startswith("https://"):
                        payload["profile_picture_url"] = url
                        image = await self._download(url)
                    else:
                        outcome = "photo_unavailable"
                        cached = None
        now = datetime.now(UTC).isoformat()
        previous = payload.get(CACHE_FIELD)
        state = dict(cast(dict[str, object], previous)) if isinstance(previous, dict) else {}
        state.update(checked_at=now, outcome="stored" if image else outcome)
        if image:
            data, kind = image
            digest = sha256(data).hexdigest()
            key = f"avatars/{source.account}/{digest}"
            if self.storage:
                try:
                    with TemporaryDirectory(prefix="account-avatar-") as directory:
                        path = Path(directory) / "avatar"
                        path.write_bytes(data)
                        await cast(AvatarStorage, self.storage).put_object(key, path, kind)
                except Exception:
                    return cached
                state.update(
                    storage_key=key,
                    content_type=kind,
                    sha256=digest,
                    byte_size=len(data),
                    cached_at=now,
                    source_hash=_url_hash(payload.get("profile_picture_url")),
                    generation=source.generation,
                )
        payload[CACHE_FIELD] = state
        # Recheck owner and the exact authorization snapshot after external I/O.
        # A stale request must never overwrite a reconnect's fresh profile.
        async with self.sessions() as session:
            await session.scalar(
                select(SocialConnection)
                .where(SocialConnection.id == source.connection)
                .with_for_update()
            )
            await session.scalar(
                select(SocialAccount).where(SocialAccount.id == source.account).with_for_update()
            )
            current = await self._source(session, principal, source.account)
            if current != source:
                return None
            account = await session.get(SocialAccount, source.account)
            assert account
            account.raw_payload = payload
            await session.commit()
        return image or cached

    async def _download(self, url: object) -> tuple[bytes, str] | None:
        if not isinstance(url, str) or not url.startswith("https://"):
            return None
        try:
            image = await self.downloader.download(url, "image")
        except ContentMediaAcquisitionError:
            return None
        try:
            if image.content_type not in TYPES or not 0 < image.path.stat().st_size <= MAX_BYTES:
                return None
            return image.path.read_bytes(), image.content_type
        finally:
            image.path.unlink(missing_ok=True)


def _age(value: object) -> float:
    if isinstance(value, str):
        try:
            return (datetime.now(UTC) - datetime.fromisoformat(value)).total_seconds()
        except (ValueError, TypeError):
            pass
    return timedelta.max.total_seconds()


def _url_hash(value: object) -> str | None:
    return sha256(value.encode()).hexdigest() if isinstance(value, str) else None
