import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from os import environ
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.content.media_assets import RegisterContentMediaAssetInput
from app.content.models import (
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
    ContentTranscript,
    ContentTranscriptSegment,
)
from app.content.transcripts import (
    ContentTranscriptNotFoundError,
    GeneratedTranscriptConflictError,
    GeneratedTranscriptInput,
    ListContentTranscripts,
    RegisterContentTranscript,
    RegisterContentTranscriptInput,
    RegisterGeneratedTranscript,
    TranscriptSegmentV1,
)
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.content_media_asset_uow import (
    SqlAlchemyContentMediaAssetUnitOfWork,
)
from app.infrastructure.persistence.content_transcript_uow import (
    SqlAlchemyContentTranscriptUnitOfWork,
)
from app.infrastructure.persistence.content_transcripts import (
    SqlAlchemyContentTranscriptReadRepository,
)
from app.social.models import SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_transcripts_are_owned_idempotent_ordered_and_rollback_safe() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    now = datetime(2026, 9, 10, tzinfo=UTC)
    creator_id, foreign_creator_id, account_id = uuid4(), uuid4(), uuid4()
    content_id, empty_content_id = uuid4(), uuid4()
    media_ids: list[UUID] = []
    transcript_ids: list[UUID] = []
    rollback_sha = "f" * 64
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Transcript creator"),
                Creator(id=foreign_creator_id, display_name="Foreign creator"),
                SocialAccount(
                    id=account_id,
                    creator_id=creator_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=str(account_id),
                    raw_payload={},
                    fetched_at=now,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                content(content_id, account_id, now),
                content(empty_content_id, account_id, now),
            ]
        )
        await session.commit()
    try:
        first_media, empty_media = await register_media(creator_id, content_id, empty_content_id)
        referenced_media = uuid4()
        async with SessionLocal() as session:
            session.add(
                ContentMediaAsset(
                    id=referenced_media,
                    content_item_id=content_id,
                    source_url="https://provider.example/referenced",
                    acquisition_state=ContentMediaAcquisitionState.REFERENCED,
                    media_kind=ContentMediaKind.VIDEO,
                )
            )
            await session.commit()
        media_ids = [first_media, empty_media, referenced_media]
        register = RegisterContentTranscript(SqlAlchemyContentTranscriptUnitOfWork())
        first = await register.execute(
            input_data(creator_id, content_id, first_media, "en", "original", "c" * 64)
        )
        duplicate = await register.execute(
            input_data(creator_id, content_id, first_media, "en", "changed", "c" * 64)
        )
        second = await register.execute(
            input_data(creator_id, content_id, first_media, "fr", "second", "d" * 64)
        )
        transcript_ids = [first.id, second.id]
        assert duplicate.id == first.id and duplicate.text == "original"
        async with SessionLocal() as session:
            await session.execute(
                update(ContentTranscript)
                .where(ContentTranscript.id.in_(transcript_ids))
                .values(created_at=now)
            )
            await session.commit()
        reader = ListContentTranscripts(SqlAlchemyContentTranscriptReadRepository())
        listed = await reader.execute(creator_id, content_id, first_media)
        assert [item.id for item in listed] == sorted(transcript_ids, reverse=True)
        assert await reader.execute(creator_id, empty_content_id, empty_media) == ()
        for rejected in (
            input_data(foreign_creator_id, content_id, first_media, "de", "foreign", "e" * 64),
            input_data(creator_id, empty_content_id, first_media, "de", "mismatch", "e" * 64),
            input_data(creator_id, content_id, referenced_media, "de", "referenced", "e" * 64),
        ):
            with pytest.raises(ContentTranscriptNotFoundError):
                await register.execute(rejected)
            async with SessionLocal() as session:
                assert await scoped_count(session, first_media) == 2
        with pytest.raises(RuntimeError):
            async with SqlAlchemyContentTranscriptUnitOfWork() as uow:
                staged = await uow.transcripts.register(
                    input_data(creator_id, content_id, first_media, "de", "rollback", rollback_sha)
                )
                assert staged is not None
                raise RuntimeError("rollback")
        async with SessionLocal() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(ContentTranscript)
                    .where(
                        ContentTranscript.media_asset_id == first_media,
                        ContentTranscript.sha256 == rollback_sha,
                    )
                )
                == 0
            )
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentTranscript).where(ContentTranscript.id.in_(transcript_ids))
            )
            await session.execute(
                delete(ContentMediaAsset).where(ContentMediaAsset.id.in_(media_ids))
            )
            await session.execute(
                delete(ContentItem).where(ContentItem.id.in_([content_id, empty_content_id]))
            )
            await session.execute(delete(SocialAccount).where(SocialAccount.id == account_id))
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, foreign_creator_id]))
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_generated_transcripts_persist_idempotently_and_concurrently() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    now = datetime(2026, 9, 23, tzinfo=UTC)
    creator_id, account_id, content_id = uuid4(), uuid4(), uuid4()
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="STT foundation"))
        session.add(SocialAccount(
            id=account_id, creator_id=creator_id, platform=SocialPlatform.INSTAGRAM,
            external_account_id=str(account_id), raw_payload={}, fetched_at=now,
        ))
        await session.flush()
        session.add(content(content_id, account_id, now))
        await session.commit()
    media_id: UUID | None = None
    other_media_id: UUID | None = None
    try:
        media_id, other_media_id = await register_media(creator_id, content_id, content_id)
        service = RegisterGeneratedTranscript(SqlAlchemyContentTranscriptUnitOfWork())
        segments = (
            TranscriptSegmentV1(
                ordinal=0, start_seconds=Decimal("0.000"),
                end_seconds=Decimal("0.800"), text="hello",
            ),
            TranscriptSegmentV1(
                ordinal=1, start_seconds=Decimal("0.800"),
                end_seconds=Decimal("1.400"), text="world",
            ),
        )
        data = GeneratedTranscriptInput(
            asset_id=media_id, stt_version=1, model_id="fixture-model",
            config_version="v1", language="en", text="hello world", segments=segments,
        )
        first, second = await asyncio.gather(
            service.execute(data),
            RegisterGeneratedTranscript(SqlAlchemyContentTranscriptUnitOfWork()).execute(data),
        )
        assert first.transcript.id == second.transcript.id
        assert first.transcript.origin == "stt"
        assert first.transcript.sha256 == sha256(b"hello world").hexdigest()
        reader = SqlAlchemyContentTranscriptReadRepository()
        assert await reader.get_generated(media_id, 1, "fixture-model", "v1") == first
        empty_same_language = await service.execute(GeneratedTranscriptInput(
            asset_id=media_id, stt_version=2, model_id="silence-model",
            config_version="v1", language="en", text="", segments=(),
        ))
        evidence = await reader.list_for_content(creator_id, content_id, 25)
        assert evidence is not None and {
            row.id for row in evidence if row.media_asset_id == media_id
        } == {first.transcript.id}
        limited_evidence = await reader.list_for_content(creator_id, content_id, 1)
        assert limited_evidence is not None and [row.id for row in limited_evidence] == [
            first.transcript.id
        ]
        assert await reader.get_generated(media_id, 2, "silence-model", "v1") == (
            empty_same_language
        )
        assert other_media_id is not None
        empty_only = await service.execute(GeneratedTranscriptInput(
            asset_id=other_media_id, stt_version=1, model_id="silence-model",
            config_version="v1", language="en", text="", segments=(),
        ))
        empty_without_language = await service.execute(GeneratedTranscriptInput(
            asset_id=other_media_id, stt_version=2, model_id="silence-model",
            config_version="v1", language=None, text="", segments=(),
        ))
        evidence = await reader.list_for_content(creator_id, content_id, 25)
        assert evidence is not None and [row.id for row in evidence] == [first.transcript.id]
        canonical_empty = await ListContentTranscripts(reader).execute(
            creator_id, content_id, other_media_id
        )
        assert {row.id for row in canonical_empty} == {
            empty_only.transcript.id, empty_without_language.transcript.id
        }
        other_manual = await RegisterContentTranscript(
            SqlAlchemyContentTranscriptUnitOfWork()
        ).execute(input_data(
            creator_id, content_id, other_media_id, "fr", "French manual", "e" * 64
        ))
        evidence = await reader.list_for_content(creator_id, content_id, 25)
        assert evidence is not None and {row.id for row in evidence} == {
            first.transcript.id, other_manual.id
        }
        other_machine = await service.execute(GeneratedTranscriptInput(
            asset_id=other_media_id, stt_version=3, model_id="spoken-model",
            config_version="v1", language="en", text="English speech", segments=segments,
        ))
        evidence = await reader.list_for_content(creator_id, content_id, 25)
        assert evidence is not None and {row.id for row in evidence} == {
            first.transcript.id, other_manual.id, other_machine.transcript.id
        }
        with pytest.raises(GeneratedTranscriptConflictError):
            await service.execute(GeneratedTranscriptInput(
                asset_id=media_id, stt_version=1, model_id="fixture-model",
                config_version="v1", language="en", text="different", segments=segments,
            ))
        with pytest.raises(GeneratedTranscriptConflictError):
            await service.execute(GeneratedTranscriptInput(
                asset_id=media_id, stt_version=1, model_id="fixture-model",
                config_version="v1", language="en", text="hello world", segments=(
                    TranscriptSegmentV1(
                        ordinal=0, start_seconds=Decimal("0.000"),
                        end_seconds=Decimal("1.400"), text="hello world",
                    ),
                ),
            ))
        other = await service.execute(GeneratedTranscriptInput(
            asset_id=media_id, stt_version=2, model_id="other-model",
            config_version="v1", language=None, text="", segments=(),
        ))
        assert other.transcript.id != first.transcript.id
        assert other.segments == ()
        assert await reader.get_generated(media_id, 2, "other-model", "v1") == other
        listed = await ListContentTranscripts(reader).execute(creator_id, content_id, media_id)
        assert {row.id for row in listed} == {
            first.transcript.id, empty_same_language.transcript.id, other.transcript.id
        }
        evidence = await reader.list_for_content(creator_id, content_id, 25)
        assert evidence is not None and {
            row.id for row in evidence if row.media_asset_id == media_id
        } == {first.transcript.id}
        async with SessionLocal() as session:
            assert await session.scalar(select(func.count()).select_from(ContentTranscript).where(
                ContentTranscript.media_asset_id == media_id
            )) == 3
            assert await session.scalar(
                select(func.count()).select_from(ContentTranscriptSegment).where(
                    ContentTranscriptSegment.transcript_id == first.transcript.id
                )
            ) == 2
        newer = await service.execute(GeneratedTranscriptInput(
            asset_id=media_id, stt_version=3, model_id="newer-model",
            config_version="v1", language="en", text="newer speech", segments=segments,
        ))
        evidence = await reader.list_for_content(creator_id, content_id, 25)
        assert evidence is not None and {
            row.id for row in evidence if row.media_asset_id == media_id
        } == {newer.transcript.id}
        manual = await RegisterContentTranscript(SqlAlchemyContentTranscriptUnitOfWork()).execute(
            input_data(creator_id, content_id, media_id, "en", "manual speech", "d" * 64)
        )
        evidence = await reader.list_for_content(creator_id, content_id, 25)
        assert evidence is not None and {
            row.id for row in evidence if row.media_asset_id == media_id
        } == {manual.id}
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(ContentMediaAsset).where(
                ContentMediaAsset.id.in_(
                    media for media in (media_id, other_media_id) if media is not None
                )
            ))
            await session.execute(delete(ContentItem).where(ContentItem.id == content_id))
            await session.execute(delete(SocialAccount).where(SocialAccount.id == account_id))
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


async def register_media(
    creator_id: UUID, content_id: UUID, empty_content_id: UUID
) -> tuple[UUID, UUID]:
    async with SqlAlchemyContentMediaAssetUnitOfWork() as uow:
        first = await uow.content_media_assets.register(
            RegisterContentMediaAssetInput(
                creator_id, content_id, "one", "video", "video/mp4", 1, "a" * 64
            )
        )
        empty = await uow.content_media_assets.register(
            RegisterContentMediaAssetInput(
                creator_id, empty_content_id, "two", "video", "video/mp4", 1, "b" * 64
            )
        )
        await uow.commit()
    assert first is not None and empty is not None
    return first.id, empty.id


def content(content_id: UUID, account_id: UUID, now: datetime) -> ContentItem:
    return ContentItem(
        id=content_id,
        social_account_id=account_id,
        platform=SocialPlatform.INSTAGRAM,
        external_content_id=str(content_id),
        kind=ContentKind.SHORT_VIDEO,
        raw_payload={},
        fetched_at=now,
    )


def input_data(
    creator_id: UUID, content_id: UUID, media_id: UUID, language: str, text: str, sha256: str
) -> RegisterContentTranscriptInput:
    return RegisterContentTranscriptInput(creator_id, content_id, media_id, language, text, sha256)


async def scoped_count(session: AsyncSession, media_id: UUID) -> int:
    return await session.scalar(
        select(func.count())
        .select_from(ContentTranscript)
        .where(ContentTranscript.media_asset_id == media_id)
    ) or 0
