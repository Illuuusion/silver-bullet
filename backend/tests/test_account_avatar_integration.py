"""Profile-only repair, private cache, expiry and authorization fences on disposable DBs."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.content.media_acquisition import DownloadedMedia
from app.content.media_measurements import MaterializedStoredObject
from app.infrastructure.account_avatar import CACHE_FIELD, ReadAccountAvatar
from app.infrastructure.media_downloader import MediaDownloadError
from app.infrastructure.persistence.account_center import list_accounts
from app.social.application.account_discovery_dtos import DiscoveredProviderAccount
from app.social.application.errors import OAuthProviderError
from app.social.models import SocialAccount, SocialConnection
from test_browser_connections_integration import PrincipalProvider, connect, setup
from test_identity_integration import authenticate
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
URL = "https://cdn.example/avatar.jpg?signature=private"
PHOTO = b"\xff\xd8\xffprofile-photo"


class Storage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def put_object(self, key: str, source: Path, content_type: str) -> None:
        self.objects[key] = source.read_bytes()

    async def download_to_file(
        self, storage_key: str, destination: Path, *, max_bytes: int
    ) -> MaterializedStoredObject:
        data = self.objects[storage_key]
        assert len(data) <= max_bytes
        destination.write_bytes(data)
        return MaterializedStoredObject(byte_size=len(data), sha256=sha256(data).hexdigest())


class Downloader:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fail: set[str] = set()
        self.kind = "image/jpeg"
        self.data = PHOTO

    async def download(self, source_url: str, media_kind: str) -> DownloadedMedia:
        assert media_kind == "image"
        self.calls.append(source_url)
        if source_url in self.fail:
            raise MediaDownloadError("unavailable")
        with NamedTemporaryFile(delete=False) as file:
            file.write(self.data)
        return DownloadedMedia(
            Path(file.name), self.kind, len(self.data), sha256(self.data).hexdigest()
        )


class Profiles:
    provider = "instagram"

    def __init__(self, delegate: PrincipalProvider) -> None:
        self.delegate = delegate
        self.calls = 0
        self.url: str | None = URL
        self.mismatch = False
        self.error = False

    async def discover_account(self, access_token: str) -> DiscoveredProviderAccount:
        self.calls += 1
        if self.error:
            raise OAuthProviderError("permission_denied")
        account = await self.delegate.discover_account(access_token)
        return replace(
            account,
            provider_account_id="foreign" if self.mismatch else account.provider_account_id,
            raw_payload={"profile_picture_url": self.url} if self.url else {},
        )


async def fixture(db: MigrationDatabase):
    service, actor, vault, provider, persistence, issued = await setup(db)
    connected = await connect(service, actor, provider)
    assert connected.social_account_id
    principal = await authenticate(db, issued)
    profiles, downloader, storage = Profiles(provider), Downloader(), Storage()
    reader = ReadAccountAvatar(
        db.sessions, downloader, provider=profiles, vault=vault, storage=storage
    )
    return (
        service,
        actor,
        provider,
        persistence,
        connected.social_account_id,
        principal,
        profiles,
        downloader,
        storage,
        reader,
    )


async def test_existing_account_repair_persistence_reload_cache_and_no_credential_changes(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    (
        _,
        _,
        _,
        persistence,
        account_id,
        principal,
        profiles,
        downloader,
        storage,
        reader,
    ) = await fixture(db)
    async with db.sessions() as session:
        before = await session.scalar(select(SocialConnection))
        assert before
        credentials = (before.access_token_secret_ref, before.authorization_generation)
        dto = await list_accounts(session, principal, persistence)
        assert URL not in str(dto) and "secret_ref" not in str(dto)
        assert (
            cast(list[dict[str, object]], dto["accounts"])[0]["avatar_url"]
            == f"/api/workspace/accounts/{account_id}/avatar"
        )
    assert await reader.execute(principal, account_id) == (PHOTO, "image/jpeg")
    assert profiles.calls == 1 and downloader.calls == [URL]
    async with db.sessions() as session:
        account = await session.get(SocialAccount, account_id)
        current = await session.scalar(select(SocialConnection))
        assert account and current
        assert account.raw_payload["profile_picture_url"] == URL
        assert (current.access_token_secret_ref, current.authorization_generation) == credentials
        assert str(account_id) in str(account.raw_payload[CACHE_FIELD])
    # New service instance simulates API restart/reload: bytes come from private storage.
    reloaded = ReadAccountAvatar(db.sessions, downloader, storage=storage)
    assert await reloaded.execute(principal, account_id) == (PHOTO, "image/jpeg")
    assert downloader.calls == [URL]
    assert await reloaded.execute(principal, uuid4()) is None
    # A different owner fails before any provider or storage operation.
    other = await setup(db, email="other@example.com", subject="other")
    foreign = await authenticate(db, other[-1])
    assert await reader.execute(foreign, account_id) is None
    assert profiles.calls == 1


@pytest.mark.parametrize(
    "mode", ["missing", "expired_url", "provider_error", "mismatch", "unsafe_type", "oversize"]
)
async def test_unavailable_or_expired_photo(
    isolated_migration_db: MigrationDatabase,
    mode: str,
) -> None:
    db = isolated_migration_db
    _, _, _, _, account_id, principal, profiles, downloader, _, reader = await fixture(db)
    if mode == "missing":
        profiles.url = None
    elif mode == "provider_error":
        profiles.error = True
    elif mode == "mismatch":
        profiles.mismatch = True
    elif mode == "expired_url":
        async with db.sessions.begin() as session:
            account = await session.get(SocialAccount, account_id)
            assert account
            account.raw_payload = {
                **account.raw_payload,
                "profile_picture_url": "https://cdn.example/expired",
            }
        downloader.fail.add("https://cdn.example/expired")
    elif mode == "unsafe_type":
        downloader.kind = "image/svg+xml"
    else:
        downloader.data = b"a" * 1_048_577
    result = await reader.execute(principal, account_id)
    assert result == ((PHOTO, "image/jpeg") if mode == "expired_url" else None)
    assert profiles.calls == 1
    if mode != "mismatch":
        assert await reader.execute(principal, account_id) == result
        assert profiles.calls == 1  # negative cache prevents repeated Meta requests
    async with db.sessions() as session:
        account = await session.get(SocialAccount, account_id)
        assert account
        if mode == "mismatch":
            assert "profile_picture_url" not in account.raw_payload


async def test_stale_cache_refresh_outage_and_generation_fence(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    _, _, _, _, account_id, principal, profiles, downloader, _, reader = await fixture(db)
    assert await reader.execute(principal, account_id)
    async with db.sessions.begin() as session:
        account = await session.get(SocialAccount, account_id)
        assert account
        state = dict(cast(dict[str, object], account.raw_payload[CACHE_FIELD]))
        old = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        state.update(cached_at=old, checked_at=old)
        account.raw_payload = {**account.raw_payload, CACHE_FIELD: state}
    profiles.url = "https://cdn.example/new-avatar"
    downloader.data = PHOTO + b"new"
    assert await reader.execute(principal, account_id) == (PHOTO + b"new", "image/jpeg")
    assert profiles.calls == 2
    # Reconnect during provider HTTP: stale metadata cannot attach to new authorization.
    async with db.sessions.begin() as session:
        account = await session.get(SocialAccount, account_id)
        assert account
        account.raw_payload = {}
    original = profiles.discover_account

    async def reconnect_during_profile(access_token: str) -> DiscoveredProviderAccount:
        profile = await original(access_token)
        async with db.sessions.begin() as session:
            connection = await session.scalar(select(SocialConnection))
            assert connection
            connection.authorization_generation += 1
        return profile

    profiles.discover_account = reconnect_during_profile
    assert await reader.execute(principal, account_id) is None
    async with db.sessions() as session:
        account = await session.get(SocialAccount, account_id)
        assert account and account.raw_payload == {}


async def test_successful_connect_and_reconnect_store_latest_avatar(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    service, actor, _, provider, _, _ = await setup(db)
    original = provider.discover_account
    url = URL

    async def profile(access_token: str) -> DiscoveredProviderAccount:
        account = await original(access_token)
        return replace(account, raw_payload={**account.raw_payload, "profile_picture_url": url})

    provider.discover_account = profile
    first = await connect(service, actor, provider)
    async with db.sessions() as session:
        account = await session.get(SocialAccount, first.social_account_id)
        assert account and account.raw_payload["profile_picture_url"] == URL
    url = "https://cdn.example/updated"
    second = await connect(service, actor, provider)
    assert second.social_account_id == first.social_account_id
    async with db.sessions() as session:
        account = await session.get(SocialAccount, first.social_account_id)
        assert account and account.raw_payload["profile_picture_url"] == url


async def test_same_owner_avatars_are_isolated_by_account_id(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    _, actor, _, _, account_a, principal, _, downloader, _, reader = await fixture(db)
    assert await reader.execute(principal, account_a) == (PHOTO, "image/jpeg")
    account_b = uuid4()
    async with db.sessions.begin() as session:
        session.add(
            SocialAccount(
                id=account_b,
                creator_id=actor.creator_id,
                platform="instagram",
                external_account_id="second-stable-id",
                handle="same-username",
                raw_payload={"profile_picture_url": "https://cdn.example/b"},
                fetched_at=datetime.now(UTC),
            )
        )
    downloader.data = PHOTO + b"B"
    assert await reader.execute(principal, account_b) == (PHOTO + b"B", "image/jpeg")
    assert await reader.execute(principal, account_a) == (PHOTO, "image/jpeg")
    assert await reader.execute(principal, account_b) == (PHOTO + b"B", "image/jpeg")
    assert downloader.calls == [URL, "https://cdn.example/b"]


@pytest.mark.parametrize("expired", [True, False])
async def test_no_profile_request_without_usable_basic_authorization(
    isolated_migration_db: MigrationDatabase,
    expired: bool,
) -> None:
    db = isolated_migration_db
    _, _, _, _, account_id, principal, profiles, _, _, reader = await fixture(db)
    async with db.sessions.begin() as session:
        connection = await session.scalar(select(SocialConnection))
        assert connection
        if expired:
            connection.access_token_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        else:
            connection.granted_scopes = ["instagram_business_manage_insights"]
    assert await reader.execute(principal, account_id) is None
    assert profiles.calls == 0


async def test_outage_uses_bounded_stale_cache_and_cooldown(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    _, _, _, _, account_id, principal, profiles, downloader, _, reader = await fixture(db)
    assert await reader.execute(principal, account_id) == (PHOTO, "image/jpeg")
    profiles.error = True
    downloader.fail.add(URL)
    for days in [2, 8]:
        async with db.sessions.begin() as session:
            account = await session.get(SocialAccount, account_id)
            assert account
            state = dict(cast(dict[str, object], account.raw_payload[CACHE_FIELD]))
            old = (datetime.now(UTC) - timedelta(days=days)).isoformat()
            state.update(cached_at=old, checked_at=old)
            account.raw_payload = {**account.raw_payload, CACHE_FIELD: state}
        expected = (PHOTO, "image/jpeg") if days == 2 else None
        assert await reader.execute(principal, account_id) == expected
        calls = profiles.calls
        assert await reader.execute(principal, account_id) == expected
        assert profiles.calls == calls
