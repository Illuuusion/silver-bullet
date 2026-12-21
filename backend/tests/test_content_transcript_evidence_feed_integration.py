from datetime import UTC, datetime
from os import environ
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete

from app.content.models import (
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentTranscript,
)
from app.content.transcripts import ContentTranscriptNotFoundError, ListContentTranscriptEvidence
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.content_transcripts import (
    SqlAlchemyContentTranscriptReadRepository,
)
from app.social.models import SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_content_evidence_feed_is_owned_scoped_and_deterministically_ordered() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    now = datetime(2026, 9, 11, tzinfo=UTC)
    creator, foreign, account = uuid4(), uuid4(), uuid4()
    content, other, empty = uuid4(), uuid4(), uuid4()
    media = [uuid4(), uuid4(), uuid4()]
    transcripts = [
        UUID("11111111-1111-1111-1111-111111111111"),
        UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
        uuid4(),
    ]
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator, display_name="Feed"),
                Creator(id=foreign, display_name="Foreign"),
                SocialAccount(
                    id=account,
                    creator_id=creator,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=str(account),
                    raw_payload={},
                    fetched_at=now,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                ContentItem(
                    id=item,
                    social_account_id=account,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=str(item),
                    kind=ContentKind.SHORT_VIDEO,
                    raw_payload={},
                    fetched_at=now,
                )
                for item in [content, other, empty]
            ]
        )
        await session.flush()
        session.add_all(
            [
                ContentMediaAsset(
                    id=media[0],
                    content_item_id=content,
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key="a",
                    media_kind="video",
                    content_type="video/mp4",
                    byte_size=1,
                    sha256="a" * 64,
                    created_at=now,
                ),
                ContentMediaAsset(
                    id=media[1],
                    content_item_id=content,
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key="b",
                    media_kind="video",
                    content_type="video/mp4",
                    byte_size=1,
                    sha256="b" * 64,
                    created_at=now,
                ),
                ContentMediaAsset(
                    id=media[2],
                    content_item_id=other,
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key="c",
                    media_kind="video",
                    content_type="video/mp4",
                    byte_size=1,
                    sha256="c" * 64,
                    created_at=now,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                ContentTranscript(
                    id=transcripts[0],
                    media_asset_id=media[0],
                    language="en",
                    text="one",
                    sha256="d" * 64,
                    created_at=now,
                ),
                ContentTranscript(
                    id=transcripts[1],
                    media_asset_id=media[1],
                    language="ru",
                    text="Hi\nмир  \t!",
                    sha256="e" * 64,
                    created_at=now,
                ),
                ContentTranscript(
                    id=transcripts[2],
                    media_asset_id=media[2],
                    language="en",
                    text="other",
                    sha256="f" * 64,
                    created_at=now,
                ),
            ]
        )
        await session.commit()
    try:
        service = ListContentTranscriptEvidence(SqlAlchemyContentTranscriptReadRepository())
        result = await service.execute(creator, content)
        assert [
            (
                x.transcript_id,
                x.character_count,
                x.non_whitespace_character_count,
                x.line_count,
                x.whitespace_delimited_token_count,
            )
            for x in result
        ] == [(transcripts[1], 10, 6, 2, 3), (transcripts[0], 3, 3, 1, 1)]
        assert await service.execute(creator, empty) == ()
        with pytest.raises(ContentTranscriptNotFoundError):
            await service.execute(foreign, content)
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentTranscript).where(ContentTranscript.id.in_(transcripts))
            )
            await session.execute(delete(ContentMediaAsset).where(ContentMediaAsset.id.in_(media)))
            await session.execute(
                delete(ContentItem).where(ContentItem.id.in_([content, other, empty]))
            )
            await session.execute(delete(SocialAccount).where(SocialAccount.id == account))
            await session.execute(delete(Creator).where(Creator.id.in_([creator, foreign])))
            await session.commit()
        await engine.dispose()
