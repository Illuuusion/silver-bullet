import asyncio
from collections.abc import AsyncIterator, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from os import environ
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, delete, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings
from app.content.media_assets import (
    ContentMediaAssetNotFoundError,
    ListContentMediaAssets,
    RegisterContentMediaAsset,
    RegisterContentMediaAssetInput,
)
from app.content.models import (
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
)
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.content_media_asset_uow import (
    SqlAlchemyContentMediaAssetUnitOfWork,
)
from app.infrastructure.persistence.content_media_assets import (
    SqlAlchemyContentMediaAssetReadRepository,
)
from app.social.models import SocialAccount, SocialPlatform
from historical_content_fixture import insert_historical_content


@dataclass(frozen=True)
class IsolatedMigrationDatabase:
    database_url: str
    session_factory: async_sessionmaker[AsyncSession]
    engine: AsyncEngine


@pytest_asyncio.fixture
async def isolated_migration_database() -> AsyncIterator[IsolatedMigrationDatabase]:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    database_name, database_url = _temporary_database()
    await asyncio.to_thread(_create_database, database_name)
    isolated_engine = create_async_engine(database_url)
    database = IsolatedMigrationDatabase(
        database_url,
        async_sessionmaker(isolated_engine, expire_on_commit=False),
        isolated_engine,
    )
    try:
        _upgrade(database, "head")
        yield database
    finally:
        await isolated_engine.dispose()
        await asyncio.to_thread(_drop_database, database_name)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_content_media_assets_are_durable_idempotent_owned_and_ordered() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")
    now = datetime(2026, 9, 10, tzinfo=UTC)
    creator_id, foreign_id, account_id, item_id, empty_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Media"),
                Creator(id=foreign_id, display_name="Foreign"),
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
                ContentItem(
                    id=item_id,
                    social_account_id=account_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=str(item_id),
                    kind=ContentKind.SHORT_VIDEO,
                    raw_payload={},
                    fetched_at=now,
                ),
                ContentItem(
                    id=empty_id,
                    social_account_id=account_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=str(empty_id),
                    kind=ContentKind.SHORT_VIDEO,
                    raw_payload={},
                    fetched_at=now,
                ),
            ]
        )
        await session.commit()
    asset_ids: list[UUID] = []
    try:
        register = RegisterContentMediaAsset(SqlAlchemyContentMediaAssetUnitOfWork())
        first = await register.execute(media_command(creator_id, item_id, "a" * 64, "one"))
        duplicate = await register.execute(media_command(creator_id, item_id, "a" * 64, "changed"))
        second = await register.execute(media_command(creator_id, item_id, "b" * 64, "two"))
        asset_ids = [first.id, second.id]
        async with SessionLocal() as session:
            await session.execute(
                update(ContentMediaAsset)
                .where(ContentMediaAsset.id.in_(asset_ids))
                .values(created_at=now)
            )
            await session.commit()
        listed = await ListContentMediaAssets(SqlAlchemyContentMediaAssetReadRepository()).execute(
            creator_id, item_id
        )
        assert duplicate == first
        assert [a.id for a in listed] == sorted(asset_ids, reverse=True)
        assert (
            first.storage_key == "one"
            and first.media_kind == "video"
            and first.content_type == "video/mp4"
            and first.byte_size == 12
            and first.sha256 == "a" * 64
        )
        async with SessionLocal() as session:
            assert (
                await session.scalar(
                    select(ContentMediaAsset.acquisition_state).where(
                        ContentMediaAsset.id == first.id
                    )
                )
                == ContentMediaAcquisitionState.STORED
            )
        assert (
            await ListContentMediaAssets(SqlAlchemyContentMediaAssetReadRepository()).execute(
                creator_id, empty_id
            )
            == ()
        )
        with pytest.raises(ContentMediaAssetNotFoundError):
            await register.execute(media_command(foreign_id, item_id, "c" * 64, "foreign"))
        with pytest.raises(ContentMediaAssetNotFoundError):
            await ListContentMediaAssets(SqlAlchemyContentMediaAssetReadRepository()).execute(
                foreign_id, item_id
            )
        with pytest.raises(RuntimeError):
            async with SqlAlchemyContentMediaAssetUnitOfWork() as uow:
                staged = await uow.content_media_assets.register(
                    media_command(creator_id, item_id, "d" * 64, "rolled-back")
                )
                assert staged is not None
                raise RuntimeError("force rollback")
        async with SessionLocal() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(ContentMediaAsset)
                    .where(ContentMediaAsset.id.in_(asset_ids))
                )
                == 2
            )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(ContentMediaAsset)
                    .where(ContentMediaAsset.sha256 == "d" * 64)
                )
                == 0
            )
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentMediaAsset).where(ContentMediaAsset.id.in_(asset_ids))
            )
            await session.execute(
                delete(ContentItem).where(ContentItem.id.in_([item_id, empty_id]))
            )
            await session.execute(delete(SocialAccount).where(SocialAccount.id == account_id))
            await session.execute(delete(Creator).where(Creator.id.in_([creator_id, foreign_id])))
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_transcript_stt_migration_preserves_manual_rows_and_guards_downgrade(
    isolated_migration_database: IsolatedMigrationDatabase,
) -> None:
    database = isolated_migration_database
    now = datetime(2026, 9, 23, tzinfo=UTC)
    creator_id, account_id, item_id, asset_id, transcript_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    _downgrade(database, "0024_canonical_media_asset")
    async with database.session_factory() as session:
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
                "VALUES (:id, :item, 'stored', 'opaque/manual.mp4', 'video', 'video/mp4', 1, :sha)"
            ),
            {"id": asset_id, "item": item_id, "sha": "a" * 64},
        )
        await session.execute(
            text(
                "INSERT INTO content_transcripts (id, media_asset_id, language, text, sha256) "
                "VALUES (:id, :asset, 'en', 'manual speech', :sha)"
            ),
            {"id": transcript_id, "asset": asset_id, "sha": "b" * 64},
        )
        await session.commit()
    _upgrade(database, "0025_transcript_stt_foundation")
    async with database.session_factory() as session:
        row = await session.execute(
            text(
                "SELECT media_asset_id, language, text, sha256, origin "
                "FROM content_transcripts WHERE id = :id"
            ),
            {"id": transcript_id},
        )
        assert row.one() == (asset_id, "en", "manual speech", "b" * 64, "manual")
        assert (
            await session.scalar(text("SELECT to_regclass('content_transcript_segments')"))
            == "content_transcript_segments"
        )
        await session.execute(
            text(
                "INSERT INTO content_transcripts "
                "(id, media_asset_id, language, text, sha256, origin, "
                "stt_version, model_id, config_version) "
                "VALUES (:id, :asset, NULL, '', :sha, 'stt', 1, 'fixture', 'v1')"
            ),
            {"id": uuid4(), "asset": asset_id, "sha": "c" * 64},
        )
        await session.commit()
    with pytest.raises(RuntimeError, match="generated transcripts"):
        _downgrade(database, "0024_canonical_media_asset")


def media_command(
    creator_id: UUID, item_id: UUID, sha256: str, key: str
) -> RegisterContentMediaAssetInput:
    return RegisterContentMediaAssetInput(
        creator_id, item_id, key, "video", "video/mp4", 12, sha256
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_canonical_media_asset_migration_guards_downgrade_data_loss(
    isolated_migration_database: IsolatedMigrationDatabase,
) -> None:
    now = datetime(2026, 9, 10, tzinfo=UTC)
    creator_id, account_id, item_id, asset_id = uuid4(), uuid4(), uuid4(), uuid4()
    database = isolated_migration_database
    _downgrade(database, "0024_canonical_media_asset")
    async with database.session_factory() as session:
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
                "VALUES (:id, :item_id, 'stored', 'opaque/compatible.mp4', "
                "'video', 'video/mp4', 1, :sha)"
            ),
            {"id": asset_id, "item_id": item_id, "sha": "a" * 64},
        )
        await session.flush()
        created_at = await session.scalar(
            text("SELECT created_at FROM content_media_assets WHERE id = :id"),
            {"id": asset_id},
        )
        assert created_at is not None
        await session.execute(
            text("UPDATE content_media_assets SET updated_at = :updated WHERE id = :id"),
            {"id": asset_id, "updated": created_at},
        )
        await session.commit()
    _downgrade(database, "0023_metric_horizon_collection_attempt")
    _upgrade(database, "0024_canonical_media_asset")
    async with database.session_factory() as session:
        version = await session.scalar(text("SELECT version_num FROM alembic_version"))
        stored_state = await session.scalar(
            text("SELECT acquisition_state FROM content_media_assets WHERE id = :id"),
            {"id": asset_id},
        )
    assert version == "0024_canonical_media_asset"
    assert stored_state == ContentMediaAcquisitionState.STORED


@pytest.mark.integration
@pytest.mark.asyncio
async def test_canonical_media_asset_migration_refuses_canonical_only_data(
    isolated_migration_database: IsolatedMigrationDatabase,
) -> None:
    now = datetime(2026, 9, 10, tzinfo=UTC)
    creator_id, account_id, item_id, asset_id = uuid4(), uuid4(), uuid4(), uuid4()
    database = isolated_migration_database
    async with database.session_factory() as session:
        session.add(Creator(id=creator_id, display_name="Migration guard"))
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
        session.add(
            ContentItem(
                id=item_id,
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(item_id),
                kind=ContentKind.SHORT_VIDEO,
                raw_payload={},
                fetched_at=now,
            )
        )
        session.add(
            ContentMediaAsset(
                id=asset_id,
                content_item_id=item_id,
                source_url="https://provider.example/media",
                acquisition_state=ContentMediaAcquisitionState.REFERENCED,
                media_kind=ContentMediaKind.VIDEO,
            )
        )
        await session.commit()
    with pytest.raises(Exception, match="canonical-only media data"):
        _downgrade(database, "0023_metric_horizon_collection_attempt")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_canonical_media_asset_migration_refuses_distinct_updated_at(
    isolated_migration_database: IsolatedMigrationDatabase,
) -> None:
    now = datetime(2026, 9, 10, tzinfo=UTC)
    creator_id, account_id, item_id, asset_id = uuid4(), uuid4(), uuid4(), uuid4()
    database = isolated_migration_database
    _downgrade(database, "0024_canonical_media_asset")
    async with database.session_factory() as session:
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
                "VALUES (:id, :item_id, 'stored', 'opaque/updated-at.mp4', "
                "'video', 'video/mp4', 1, :sha)"
            ),
            {"id": asset_id, "item_id": item_id, "sha": "b" * 64},
        )
        await session.flush()
        created_at = await session.scalar(
            text("SELECT created_at FROM content_media_assets WHERE id = :id"),
            {"id": asset_id},
        )
        assert created_at is not None
        updated_at = created_at + timedelta(seconds=1)
        await session.execute(
            text("UPDATE content_media_assets SET updated_at = :updated WHERE id = :id"),
            {"id": asset_id, "updated": updated_at},
        )
        await session.commit()
    with pytest.raises(Exception, match="canonical-only media data"):
        _downgrade(database, "0023_metric_horizon_collection_attempt")
    async with database.session_factory() as session:
        version = await session.scalar(text("SELECT version_num FROM alembic_version"))
        persisted_updated_at = await session.scalar(
            text("SELECT updated_at FROM content_media_assets WHERE id = :id"),
            {"id": asset_id},
        )
    assert version == "0024_canonical_media_asset"
    assert persisted_updated_at == updated_at


def _alembic_config() -> Config:
    backend_root = Path(__file__).resolve().parents[1]
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    return config


def _temporary_database() -> tuple[str, str]:
    database_name = f"stage3_migration_{uuid4().hex}"
    database_url = make_url(get_settings().database_url).set(database=database_name)
    return database_name, database_url.render_as_string(hide_password=False)


def _create_database(database_name: str) -> None:
    admin_engine = create_engine(
        make_url(get_settings().database_url).set(
            drivername="postgresql+psycopg", database="postgres"
        ),
        isolation_level="AUTOCOMMIT",
    )
    try:
        with admin_engine.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{database_name}"'))
    finally:
        admin_engine.dispose()


def _drop_database(database_name: str) -> None:
    admin_engine = create_engine(
        make_url(get_settings().database_url).set(
            drivername="postgresql+psycopg", database="postgres"
        ),
        isolation_level="AUTOCOMMIT",
    )
    try:
        with admin_engine.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{database_name}" WITH (FORCE)'))
    finally:
        admin_engine.dispose()


@contextmanager
def _alembic_database(database_url: str) -> Generator[None]:
    previous_database_url = environ.get("APP_DATABASE_URL")
    environ["APP_DATABASE_URL"] = database_url
    get_settings.cache_clear()
    try:
        yield
    finally:
        if previous_database_url is None:
            environ.pop("APP_DATABASE_URL")
        else:
            environ["APP_DATABASE_URL"] = previous_database_url
        get_settings.cache_clear()


def _upgrade(database: IsolatedMigrationDatabase, revision: str) -> None:
    with _alembic_database(database.database_url):
        command.upgrade(_alembic_config(), revision)


def _downgrade(database: IsolatedMigrationDatabase, revision: str) -> None:
    with _alembic_database(database.database_url):
        command.downgrade(_alembic_config(), revision)
