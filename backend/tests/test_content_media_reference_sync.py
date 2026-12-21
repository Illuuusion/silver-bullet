from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.content.models import ContentMediaAcquisitionState, ContentMediaAsset, ContentMediaKind
from app.infrastructure.persistence.social_content import (
    SqlAlchemyContentMediaReferenceRepository,
    provider_media_slot_advisory_keys,
)
from app.social.application.errors import PersistenceConflictError
from app.workflows.media_outbox import MEDIA_ACQUISITION_REQUESTED


class ScalarRows:
    def __init__(self, rows: list[ContentMediaAsset]) -> None:
        self._rows = rows

    def all(self) -> list[ContentMediaAsset]:
        return self._rows


def reference_asset(
    content_item_id: UUID, source_url: str, *, state: ContentMediaAcquisitionState
) -> ContentMediaAsset:
    return ContentMediaAsset(
        id=uuid4(),
        content_item_id=content_item_id,
        source_url=source_url,
        acquisition_state=state,
        media_kind=ContentMediaKind.VIDEO,
    )


def repository_with_rows(
    rows: list[ContentMediaAsset],
) -> tuple[SqlAlchemyContentMediaReferenceRepository, AsyncMock]:
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = ScalarRows(rows)
    session.add = MagicMock()
    return SqlAlchemyContentMediaReferenceRepository(cast(AsyncSession, session)), session


@pytest.mark.asyncio
async def test_first_provider_reference_creates_referenced_video() -> None:
    content_item_id = uuid4()
    repository, session = repository_with_rows([])

    await repository.upsert_reference(content_item_id, "video", "https://cdn.example/a")

    created, intent = [call.args[0] for call in session.add.call_args_list]
    assert created.content_item_id == content_item_id
    assert created.media_kind == ContentMediaKind.VIDEO
    assert created.acquisition_state == ContentMediaAcquisitionState.REFERENCED
    assert created.source_url == "https://cdn.example/a"
    assert intent.event_type == MEDIA_ACQUISITION_REQUESTED
    assert intent.payload == {"asset_id": str(created.id), "source_revision": 1}
    session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_same_url_is_idempotent_and_rotation_preserves_referenced_asset_id() -> None:
    content_item_id = uuid4()
    asset = reference_asset(
        content_item_id, "https://cdn.example/a", state=ContentMediaAcquisitionState.REFERENCED
    )
    asset_id = asset.id
    repository, session = repository_with_rows([asset])

    await repository.upsert_reference(content_item_id, "video", "https://cdn.example/a")
    assert asset.source_url == "https://cdn.example/a"
    session.flush.assert_not_awaited()

    await repository.upsert_reference(content_item_id, "video", "https://cdn.example/b")
    assert asset.source_url == "https://cdn.example/b"
    assert asset.id == asset_id
    assert asset.source_revision == 2
    session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_stored_asset_ignores_rotated_provider_url() -> None:
    content_item_id = uuid4()
    asset = reference_asset(
        content_item_id, "https://cdn.example/a", state=ContentMediaAcquisitionState.STORED
    )
    repository, session = repository_with_rows([asset])

    await repository.upsert_reference(content_item_id, "video", "https://cdn.example/b")

    assert asset.source_url == "https://cdn.example/a"
    session.add.assert_not_called()
    session.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_provider_reference_slots_are_deduplicated_and_locked_in_key_order() -> None:
    first_content_item_id, second_content_item_id = uuid4(), uuid4()
    repository, session = repository_with_rows([])
    slots = (
        (second_content_item_id, "video"),
        (first_content_item_id, "image"),
        (second_content_item_id, "video"),
    )

    await repository.acquire_reference_slots(slots)

    actual_keys = [call.args[1] for call in session.execute.await_args_list]
    expected_keys = [
        {"key_one": key_one, "key_two": key_two}
        for key_one, key_two in sorted(
            {
                provider_media_slot_advisory_keys(first_content_item_id, ContentMediaKind.IMAGE),
                provider_media_slot_advisory_keys(second_content_item_id, ContentMediaKind.VIDEO),
            }
        )
    ]
    assert actual_keys == expected_keys


@pytest.mark.asyncio
async def test_multiple_historical_provider_references_fail_clearly() -> None:
    content_item_id = uuid4()
    repository, _ = repository_with_rows(
        [
            reference_asset(
                content_item_id,
                "https://cdn.example/a",
                state=ContentMediaAcquisitionState.REFERENCED,
            ),
            reference_asset(
                content_item_id,
                "https://cdn.example/b",
                state=ContentMediaAcquisitionState.REFERENCED,
            ),
        ]
    )

    with pytest.raises(PersistenceConflictError, match="Multiple provider media references"):
        await repository.upsert_reference(content_item_id, "video", "https://cdn.example/c")


def test_provider_media_slot_advisory_keys_are_stable_and_slot_specific() -> None:
    content_item_id = UUID("01020304-0506-0708-090a-0b0c0d0e0f10")

    video_keys = provider_media_slot_advisory_keys(content_item_id, ContentMediaKind.VIDEO)
    assert video_keys == provider_media_slot_advisory_keys(content_item_id, ContentMediaKind.VIDEO)
    assert video_keys != provider_media_slot_advisory_keys(content_item_id, ContentMediaKind.IMAGE)
    assert video_keys != provider_media_slot_advisory_keys(uuid4(), ContentMediaKind.VIDEO)
    assert all(-(1 << 31) <= key < (1 << 31) for key in video_keys)
