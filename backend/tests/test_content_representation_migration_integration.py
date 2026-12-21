"""Stage 9A additive migration and guarded downgrade on real PostgreSQL."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import select, text

from app.content.models import (
    ContentVideoAnalysis,
)
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import (
    isolated_migration_db as isolated_migration_db,
)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_0029_upgrade_preserves_level_one_and_guards_downgrade(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0028_media_source_revision")
    creator_id, account_id, item_id, asset_id = (uuid4() for _ in range(4))
    now = datetime.now(UTC)
    async with db.sessions() as session:
        from historical_content_fixture import insert_historical_content

        await insert_historical_content(
            session,
            creator_id=creator_id,
            account_id=account_id,
            item_id=item_id,
            fetched_at=now,
        )
        await session.execute(
            text(
                "INSERT INTO content_media_assets "
                "(id, content_item_id, acquisition_state, storage_key, media_kind, "
                "content_type, byte_size, sha256) "
                "VALUES (:id, :item, 'stored', 'migration-source', 'video', 'video/mp4', 1, :sha)"
            ),
            {"id": asset_id, "item": item_id, "sha": "a" * 64},
        )
        video = ContentVideoAnalysis(
            media_asset_id=asset_id,
            source_sha256="a" * 64,
            schema_version=1,
            measurement_version=3,
            config_version="scene-0.30",
            status="observed",
            duration_seconds=Decimal(4),
            width=800,
            height=240,
            frame_rate="25/1",
            has_video_stream=True,
            has_audio_stream=False,
            cut_count=0,
        )
        session.add(video)
        await session.commit()
        video_id = video.id
    with migration_url(db.url):
        command.upgrade(alembic_config(), "0029_content_representation")
    async with db.sessions() as session:
        assert await session.get(ContentVideoAnalysis, video_id) is not None
        columns = (
            (
                await session.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'content_representations' ORDER BY ordinal_position"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {
            "media_asset_id",
            "source_sha256",
            "input_sha256",
            "video_analysis_id",
            "transcript_id",
            "audio_analysis_id",
            "ocr_analysis_id",
            "evidence",
        } <= set(columns)
    # The current ORM includes Stage 11.5 availability; exercise the 0029
    # schema directly while this historical migration is checked.
    representation_id = uuid4()
    async with db.sessions() as session:
        await session.execute(
            text(
                "INSERT INTO content_representations "
                "(id, media_asset_id, source_sha256, schema_version, representation_version, "
                "input_sha256, video_analysis_id, duration_seconds, evidence) "
                "VALUES (:id, :asset_id, :sha, 1, 1, :input_sha, :video_id, 4, "
                "CAST(:evidence AS jsonb))"
            ),
            {
                "id": representation_id,
                "asset_id": asset_id,
                "sha": "a" * 64,
                "input_sha": "b" * 64,
                "video_id": video_id,
                "evidence": "{}",
            },
        )
        await session.commit()
    async with db.sessions() as session:
        assert (
            await session.scalar(
                text("SELECT video_analysis_id FROM content_representations WHERE id = :id"),
                {"id": representation_id},
            )
            == video_id
        )
    with migration_url(db.url), pytest.raises(RuntimeError, match="cannot downgrade"):
        command.downgrade(alembic_config(), "0028_media_source_revision")
    async with db.sessions() as session:
        await session.execute(
            text("DELETE FROM content_representations WHERE id = :id"),
            {"id": representation_id},
        )
        await session.commit()
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0028_media_source_revision")
        command.upgrade(alembic_config(), "0029_content_representation")
    async with db.sessions() as session:
        assert (
            await session.scalar(
                select(ContentVideoAnalysis.id).where(ContentVideoAnalysis.id == video_id)
            )
            == video_id
        )
