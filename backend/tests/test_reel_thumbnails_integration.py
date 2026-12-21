"""Disposable PostgreSQL thumbnail priority, tenant isolation and deletion."""

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import delete

from app.content.media_measurements import MaterializedStoredObject
from app.content.models import ContentItem, ContentMediaAsset
from app.creators.models import Creator
from app.infrastructure.reel_thumbnails import ReadReelThumbnail
from app.social.models import SocialAccount
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class Storage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {
            "cover": b"provider-cover",
            "frame": b"video-frame",
            "legacy": b"stored-preview",
        }
        self.calls: list[str] = []

    async def download_to_file(
        self, storage_key: str, destination: Path, *, max_bytes: int
    ) -> MaterializedStoredObject:
        self.calls.append(storage_key)
        data = self.objects[storage_key]
        assert len(data) <= max_bytes
        destination.write_bytes(data)
        return MaterializedStoredObject(byte_size=len(data), sha256=sha256(data).hexdigest())


async def test_stored_cover_priority_reload_fallback_ownership_and_deleted_source(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator, account, content = uuid4(), uuid4(), uuid4()
    storage = Storage()
    now = datetime.now(UTC)
    async with db.sessions.begin() as session:
        session.add(Creator(id=creator, display_name="Synthetic"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account,
                creator_id=creator,
                platform="instagram",
                external_account_id=str(account),
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        session.add(
            ContentItem(
                id=content,
                social_account_id=account,
                platform="instagram",
                external_content_id="synthetic",
                kind="short_video",
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        for key, data in storage.objects.items():
            session.add(
                ContentMediaAsset(
                    content_item_id=content,
                    media_kind="image",
                    acquisition_state="stored",
                    storage_key=key,
                    content_type="image/jpeg",
                    byte_size=len(data),
                    sha256=sha256(data).hexdigest(),
                    source_url="https://cdn.example/expired.jpg" if key == "cover" else None,
                    preview_source="provider_thumbnail"
                    if key == "cover"
                    else "video_frame"
                    if key == "frame"
                    else None,
                )
            )
    reader = ReadReelThumbnail(storage, db.sessions)
    assert await reader.execute(uuid4(), content) is None
    assert not storage.calls  # Foreign ownership fails before any storage I/O.
    assert await reader.execute(creator, content) == (b"provider-cover", "image/jpeg")
    assert await ReadReelThumbnail(storage, db.sessions).execute(creator, content) == (
        b"provider-cover",
        "image/jpeg",
    )
    del storage.objects["cover"]
    assert await reader.execute(creator, content) == (b"stored-preview", "image/jpeg")
    del storage.objects["legacy"]
    assert await reader.execute(creator, content) == (b"video-frame", "image/jpeg")
    async with db.sessions.begin() as session:
        await session.execute(
            delete(ContentMediaAsset).where(ContentMediaAsset.content_item_id == content)
        )
        await session.execute(delete(ContentItem).where(ContentItem.id == content))
    storage.calls.clear()
    assert await reader.execute(creator, content) is None
    assert not storage.calls
