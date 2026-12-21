from datetime import UTC, datetime
from os import environ
from uuid import uuid4

import pytest
from sqlalchemy import delete

from app.content.models import (
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentTranscript,
)
from app.content.transcripts import ContentTranscriptNotFoundError, GetContentTranscriptEvidence
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.content_transcripts import (
    SqlAlchemyContentTranscriptReadRepository,
)
from app.social.models import SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_evidence_is_owned_and_rejects_foreign_or_mismatched_graphs() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    now = datetime(2026, 9, 10, tzinfo=UTC)
    creator, foreign, account = uuid4(), uuid4(), uuid4()
    content_ids = [uuid4(), uuid4()]
    asset_ids = [uuid4(), uuid4()]
    transcript_ids = [uuid4(), uuid4()]
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator, display_name="Evidence"),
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
                    id=content_id,
                    social_account_id=account,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=str(content_id),
                    kind=ContentKind.SHORT_VIDEO,
                    raw_payload={},
                    fetched_at=now,
                )
                for content_id in content_ids
            ]
        )
        await session.flush()
        session.add_all(
            [
                ContentMediaAsset(
                    id=asset_ids[i],
                    content_item_id=content_ids[i],
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key=str(asset_ids[i]),
                    media_kind="video",
                    content_type="video/mp4",
                    byte_size=1,
                    sha256=str(i) * 64,
                    created_at=now,
                )
                for i in range(2)
            ]
        )
        await session.flush()
        session.add_all(
            [
                ContentTranscript(
                    id=transcript_ids[0],
                    media_asset_id=asset_ids[0],
                    language="ru",
                    text="Hi\nмир  \t!",
                    sha256="a" * 64,
                    created_at=now,
                ),
                ContentTranscript(
                    id=transcript_ids[1],
                    media_asset_id=asset_ids[1],
                    language="en",
                    text="other",
                    sha256="b" * 64,
                    created_at=now,
                ),
            ]
        )
        await session.commit()
    try:
        service = GetContentTranscriptEvidence(SqlAlchemyContentTranscriptReadRepository())
        evidence = await service.execute(creator, content_ids[0], asset_ids[0], transcript_ids[0])
        assert (
            evidence.transcript_id,
            evidence.media_asset_id,
            evidence.language,
            evidence.sha256,
            evidence.character_count,
            evidence.non_whitespace_character_count,
            evidence.line_count,
            evidence.whitespace_delimited_token_count,
        ) == (transcript_ids[0], asset_ids[0], "ru", "a" * 64, 10, 6, 2, 3)
        with pytest.raises(ContentTranscriptNotFoundError):
            await service.execute(foreign, content_ids[0], asset_ids[0], transcript_ids[0])
        with pytest.raises(ContentTranscriptNotFoundError):
            await service.execute(creator, content_ids[1], asset_ids[0], transcript_ids[0])
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentTranscript).where(ContentTranscript.id.in_(transcript_ids))
            )
            await session.execute(
                delete(ContentMediaAsset).where(ContentMediaAsset.id.in_(asset_ids))
            )
            await session.execute(delete(ContentItem).where(ContentItem.id.in_(content_ids)))
            await session.execute(delete(SocialAccount).where(SocialAccount.id == account))
            await session.execute(delete(Creator).where(Creator.id.in_([creator, foreign])))
            await session.commit()
        await engine.dispose()
