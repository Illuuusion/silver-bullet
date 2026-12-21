from datetime import UTC, datetime
from os import environ
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import delete, func, select, text, update

from app.content.models import (
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
    ContentVisualObservation,
)
from app.content.visual_observations import (
    ContentVisualObservationNotFoundError,
    ListContentVisualObservations,
    RegisterContentVisualObservation,
    RegisterContentVisualObservationInput,
)
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.content_visual_observation_uow import (
    SqlAlchemyContentVisualObservationUnitOfWork,
)
from app.infrastructure.persistence.content_visual_observations import (
    SqlAlchemyContentVisualObservationReadRepository,
)
from app.social.models import SocialAccount, SocialPlatform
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
async def test_visual_observations_are_durable_owned_idempotent_and_ordered() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    now = datetime(2026, 9, 11, tzinfo=UTC)
    creator_id, foreign_creator_id = uuid4(), uuid4()
    account_id, content_id, other_content_id = uuid4(), uuid4(), uuid4()
    asset_id, empty_asset_id, referenced_asset_id = uuid4(), uuid4(), uuid4()
    observation_ids: list[UUID] = []
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Visual"),
                Creator(id=foreign_creator_id, display_name="Foreign"),
            ]
        )
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        session.add_all(
            [
                ContentItem(
                    id=content_id,
                    social_account_id=account_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=str(content_id),
                    kind=ContentKind.SHORT_VIDEO,
                    raw_payload={},
                    fetched_at=now,
                ),
                ContentItem(
                    id=other_content_id,
                    social_account_id=account_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=str(other_content_id),
                    kind=ContentKind.SHORT_VIDEO,
                    raw_payload={},
                    fetched_at=now,
                ),
                ContentMediaAsset(
                    id=asset_id,
                    content_item_id=content_id,
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key="opaque/a",
                    media_kind=ContentMediaKind.VIDEO,
                    content_type="video/mp4",
                    byte_size=1,
                    sha256="a" * 64,
                    created_at=now,
                ),
                ContentMediaAsset(
                    id=referenced_asset_id,
                    content_item_id=content_id,
                    source_url="https://provider.example/referenced",
                    acquisition_state=ContentMediaAcquisitionState.REFERENCED,
                    media_kind=ContentMediaKind.VIDEO,
                    created_at=now,
                ),
                ContentMediaAsset(
                    id=empty_asset_id,
                    content_item_id=content_id,
                    acquisition_state=ContentMediaAcquisitionState.STORED,
                    storage_key="opaque/b",
                    media_kind=ContentMediaKind.VIDEO,
                    content_type="video/mp4",
                    byte_size=1,
                    sha256="b" * 64,
                    created_at=now,
                ),
            ]
        )
        await session.commit()
    try:
        register = RegisterContentVisualObservation(SqlAlchemyContentVisualObservationUnitOfWork())
        first = await register.execute(
            RegisterContentVisualObservationInput(
                creator_id, content_id, asset_id, 10, "scene", "original", "c" * 64
            )
        )
        duplicate = await register.execute(
            RegisterContentVisualObservationInput(
                creator_id, content_id, asset_id, 10, "scene", "changed", "c" * 64
            )
        )
        second = await register.execute(
            RegisterContentVisualObservationInput(
                creator_id, content_id, asset_id, 10, "cut", "second", "d" * 64
            )
        )
        observation_ids = [first.id, second.id]
        async with SessionLocal() as session:
            await session.execute(
                update(ContentVisualObservation)
                .where(ContentVisualObservation.id.in_(observation_ids))
                .values(observed_at_ms=10)
            )
            await session.commit()
        listed = await ListContentVisualObservations(
            SqlAlchemyContentVisualObservationReadRepository()
        ).execute(creator_id, content_id, asset_id)
        assert duplicate == first and duplicate.observation == "original"
        assert [item.id for item in listed] == sorted(observation_ids)
        assert (
            await ListContentVisualObservations(
                SqlAlchemyContentVisualObservationReadRepository()
            ).execute(creator_id, content_id, empty_asset_id)
            == ()
        )
        async with SessionLocal() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(ContentVisualObservation)
                .where(ContentVisualObservation.media_asset_id == asset_id)
            )
        with pytest.raises(ContentVisualObservationNotFoundError):
            await register.execute(
                RegisterContentVisualObservationInput(
                    foreign_creator_id, content_id, asset_id, 20, "scene", "foreign", "e" * 64
                )
            )
        with pytest.raises(ContentVisualObservationNotFoundError):
            await register.execute(
                RegisterContentVisualObservationInput(
                    creator_id,
                    content_id,
                    referenced_asset_id,
                    20,
                    "scene",
                    "referenced",
                    "e" * 64,
                )
            )
        with pytest.raises(ContentVisualObservationNotFoundError):
            await register.execute(
                RegisterContentVisualObservationInput(
                    creator_id, other_content_id, asset_id, 20, "scene", "mismatch", "f" * 64
                )
            )
        async with SessionLocal() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(ContentVisualObservation)
                    .where(ContentVisualObservation.media_asset_id == asset_id)
                )
                == count
            )
        rollback_sha = "9" * 64
        with pytest.raises(RuntimeError, match="rollback"):
            async with SqlAlchemyContentVisualObservationUnitOfWork() as uow:
                staged = await uow.visual_observations.register(
                    RegisterContentVisualObservationInput(
                        creator_id,
                        content_id,
                        asset_id,
                        30,
                        "scene",
                        "staged",
                        rollback_sha,
                    )
                )
                assert staged is not None
                raise RuntimeError("rollback")
        async with SessionLocal() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(ContentVisualObservation)
                    .where(
                        ContentVisualObservation.media_asset_id == asset_id,
                        ContentVisualObservation.sha256 == rollback_sha,
                    )
                )
                == 0
            )
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentVisualObservation).where(
                    ContentVisualObservation.id.in_(observation_ids)
                )
            )
            await session.execute(
                delete(ContentMediaAsset).where(
                    ContentMediaAsset.id.in_([asset_id, empty_asset_id, referenced_asset_id])
                )
            )
            await session.execute(
                delete(ContentItem).where(ContentItem.id.in_([content_id, other_content_id]))
            )
            await session.execute(delete(SocialAccount).where(SocialAccount.id == account_id))
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, foreign_creator_id]))
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_visual_observation_migration_round_trip_restores_head(
    isolated_migration_db: MigrationDatabase,
) -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    db = isolated_migration_db
    await db.engine.dispose()
    try:
        with migration_url(db.url):
            command.downgrade(alembic_config(), "0018_content_transcript")
            command.upgrade(alembic_config(), "0019_content_visual_observation")
        async with db.sessions() as session:
            exists = await session.scalar(
                text("SELECT to_regclass('public.content_visual_observations')")
            )
        assert exists == "content_visual_observations"
        with migration_url(db.url):
            command.downgrade(alembic_config(), "0018_content_transcript")
        async with db.sessions() as session:
            removed = await session.scalar(
                text("SELECT to_regclass('public.content_visual_observations')")
            )
        assert removed is None
    finally:
        with migration_url(db.url):
            command.upgrade(alembic_config(), "head")
        async with db.sessions() as session:
            restored = await session.scalar(
                text("SELECT to_regclass('public.content_visual_observations')")
            )
        assert restored == "content_visual_observations"
        await db.engine.dispose()
