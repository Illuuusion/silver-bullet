"""Offline image reads must fail closed without network, decoding or persistence."""

from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest

from app.api.routes.account_center import get_account_avatar
from app.api.routes.workspace import get_reel_thumbnail
from app.config import get_settings
from app.infrastructure.account_avatar import AvatarSource, ReadAccountAvatar
from app.infrastructure.read_only_media import LocalImageSnapshot
from app.infrastructure.reel_thumbnails import ReadReelThumbnail

PHOTO = b"\xff\xd8\xffstored-image"


@pytest.mark.asyncio
async def test_snapshot_bounds_symlinks_and_unchanged_bytes(tmp_path: Path) -> None:
    root = tmp_path / "images"
    root.mkdir()
    key = "content/private/cover"
    target = root / sha256(key.encode()).hexdigest()
    target.write_bytes(PHOTO)
    destination = tmp_path / "temporary"
    storage = LocalImageSnapshot(root)
    result = await storage.download_to_file(key, destination, max_bytes=1024)
    assert destination.read_bytes() == PHOTO == target.read_bytes()
    assert result.sha256 == sha256(PHOTO).hexdigest()
    for unsafe in ("../cover", "https://cdn.example/photo", "/etc/passwd"):
        with pytest.raises(FileNotFoundError):
            await storage.download_to_file(unsafe, destination, max_bytes=1024)
    with pytest.raises(ValueError):
        await storage.download_to_file(key, destination, max_bytes=1)
    target.unlink()
    target.symlink_to(destination)
    with pytest.raises(OSError):
        await storage.download_to_file(key, destination, max_bytes=1024)
    target.unlink()
    target.write_bytes(b"<svg>not an allowed bitmap</svg>")
    with pytest.raises(ValueError):
        await storage.download_to_file(key, destination, max_bytes=1024)
    with pytest.raises(FileNotFoundError):
        await LocalImageSnapshot(None).download_to_file(key, destination, max_bytes=1024)


@pytest.mark.asyncio
async def test_read_only_avatar_uses_expired_cache_without_refresh_or_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = uuid4()
    key = f"avatars/{account}/photo"
    (tmp_path / sha256(key.encode()).hexdigest()).write_bytes(PHOTO)
    state = {
        "storage_key": key,
        "sha256": sha256(PHOTO).hexdigest(),
        "byte_size": len(PHOTO),
        "content_type": "image/jpeg",
        "cached_at": "2000-01-01T00:00:00+00:00",
        "source_hash": sha256(b"https://cdn.example/expired").hexdigest(),
        "generation": 1,
    }
    source = AvatarSource(
        account,
        uuid4(),
        "account",
        "instagram-graph-user",
        uuid4(),
        1,
        "subject",
        "issuer",
        "never-retrieve",
        {"_avatar_cache": state, "profile_picture_url": "https://cdn.example/expired"},
    )
    sessions = MagicMock()
    sessions.return_value.__aenter__.return_value = AsyncMock()
    reader = ReadAccountAvatar(sessions, storage=LocalImageSnapshot(tmp_path))
    monkeypatch.setattr(reader, "_source", AsyncMock(return_value=source))
    refresh = AsyncMock(side_effect=AssertionError("No refresh"))
    monkeypatch.setattr(reader, "_refresh", refresh)
    monkeypatch.setattr(
        "app.infrastructure.account_avatar.get_settings",
        lambda: type("S", (), {"read_only_enabled": True})(),
    )
    assert await reader.execute(None, account) == (PHOTO, "image/jpeg")  # type: ignore[arg-type]
    assert not refresh.called
    state["generation"] = 2
    assert await reader.execute(None, account) is None  # type: ignore[arg-type]
    state["generation"] = 1
    (tmp_path / sha256(key.encode()).hexdigest()).unlink()
    assert await reader.execute(None, account) is None  # type: ignore[arg-type]
    assert not refresh.called


def test_read_only_composition_never_constructs_network_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    settings = SimpleNamespace(read_only_enabled=True, read_only_media_root=None)
    for module in ("app.api.routes.account_center", "app.api.routes.workspace"):
        monkeypatch.setattr(module + ".get_settings", lambda: settings)
        monkeypatch.setattr(module + ".S3ObjectStorage", Mock(side_effect=AssertionError("No S3")))
    monkeypatch.setattr(
        "app.api.routes.account_center.get_browser_provider", lambda: pytest.fail("No provider")
    )
    monkeypatch.setattr(
        "app.api.routes.account_center.get_runtime_token_vault", lambda: pytest.fail("No vault")
    )
    get_account_avatar.cache_clear()
    try:
        assert isinstance(get_account_avatar().storage, LocalImageSnapshot)
        assert isinstance(get_reel_thumbnail(), ReadReelThumbnail)
    finally:
        get_account_avatar.cache_clear()
        get_settings.cache_clear()
