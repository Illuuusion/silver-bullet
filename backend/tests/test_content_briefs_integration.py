import asyncio
from datetime import UTC, datetime
from os import environ
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import delete, select, text

from app.content.models import ContentItem, ContentKind
from app.creators.models import Creator, CreatorProfileBaseline
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.content_briefs import (
    SqlAlchemyContentBriefReadRepository,
    SqlAlchemyContentBriefUnitOfWork,
)
from app.planning.content_briefs import (
    ContentBriefNotFoundError,
    ContentBriefPublicationConflictError,
    ContentBriefSourceBaselineNotFoundError,
    CreateContentBrief,
    CreateContentBriefInput,
    ListContentBriefs,
    MarkContentBriefPublished,
    MarkContentBriefReady,
)
from app.planning.models import ContentBrief, ContentBriefStatus
from app.social.models import SocialAccount, SocialPlatform
from historical_content_fixture import insert_historical_content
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
async def test_content_briefs_enforce_baseline_ownership_and_list_newest_first() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 8, tzinfo=UTC)
    creator_id, other_creator_id = uuid4(), uuid4()
    baseline_id, foreign_baseline_id = uuid4(), uuid4()
    older_id = UUID("11111111-1111-1111-1111-111111111111")
    newer_id = UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Planning creator"),
                Creator(id=other_creator_id, display_name="Other planning creator"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                CreatorProfileBaseline(
                    id=baseline_id,
                    creator_id=creator_id,
                    version=1,
                    schema_version="2",
                    evidence={"schema_version": "2", "metrics": []},
                ),
                CreatorProfileBaseline(
                    id=foreign_baseline_id,
                    creator_id=other_creator_id,
                    version=1,
                    schema_version="2",
                    evidence={"schema_version": "2", "metrics": []},
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                brief(older_id, creator_id, baseline_id, "Older", now),
                brief(newer_id, creator_id, baseline_id, "Newer", now),
            ]
        )
        await session.commit()
    try:
        reader = ListContentBriefs(SqlAlchemyContentBriefReadRepository())
        briefs = await reader.execute(creator_id, limit=1)
        all_briefs = await reader.execute(creator_id, limit=2)
        foreign_briefs = await reader.execute(other_creator_id, limit=25)

        assert [item.id for item in briefs] == [newer_id]
        assert [item.id for item in all_briefs] == [newer_id, older_id]
        assert foreign_briefs == ()
        with pytest.raises(ContentBriefSourceBaselineNotFoundError):
            await CreateContentBrief(SqlAlchemyContentBriefUnitOfWork()).execute(
                creator_id, input_data(foreign_baseline_id)
            )
        created = await CreateContentBrief(SqlAlchemyContentBriefUnitOfWork()).execute(
            creator_id, input_data(baseline_id)
        )
        assert created.creator_id == creator_id
        assert created.source_creator_profile_baseline_id == baseline_id
        assert created.status == ContentBriefStatus.DRAFT.value
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentBrief).where(
                    ContentBrief.creator_id.in_([creator_id, other_creator_id])
                )
            )
            await session.execute(
                delete(CreatorProfileBaseline).where(
                    CreatorProfileBaseline.creator_id.in_([creator_id, other_creator_id])
                )
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, other_creator_id]))
            )
            await session.commit()
        await engine.dispose()


def input_data(baseline_id: UUID) -> CreateContentBriefInput:
    return CreateContentBriefInput(
        source_creator_profile_baseline_id=baseline_id,
        objective="Grow awareness",
        concept="Behind the scenes",
        hook="The one thing I changed",
        intended_content_format="short_video",
    )


def brief(
    brief_id: UUID,
    creator_id: UUID,
    baseline_id: UUID,
    objective: str,
    created_at: datetime,
) -> ContentBrief:
    return ContentBrief(
        id=brief_id,
        creator_id=creator_id,
        source_creator_profile_baseline_id=baseline_id,
        status=ContentBriefStatus.DRAFT.value,
        objective=objective,
        concept="Behind the scenes",
        hook="The hook",
        intended_content_format="short_video",
        published_content_item_id=None,
        created_at=created_at,
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_content_brief_ready_transition_is_owned_persisted_and_concurrent_safe() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    creator_id, other_creator_id = uuid4(), uuid4()
    baseline_id, content_brief_id = uuid4(), uuid4()
    created_at = datetime(2026, 9, 8, tzinfo=UTC)
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Ready creator"),
                Creator(id=other_creator_id, display_name="Other ready creator"),
            ]
        )
        await session.flush()
        session.add(
            CreatorProfileBaseline(
                id=baseline_id,
                creator_id=creator_id,
                version=1,
                schema_version="2",
                evidence={"schema_version": "2", "metrics": []},
            )
        )
        session.add(brief(content_brief_id, creator_id, baseline_id, "Keep fields", created_at))
        await session.commit()
    try:
        service = MarkContentBriefReady(SqlAlchemyContentBriefUnitOfWork())
        first, second = await asyncio.gather(
            service.execute(creator_id, content_brief_id),
            MarkContentBriefReady(SqlAlchemyContentBriefUnitOfWork()).execute(
                creator_id, content_brief_id
            ),
        )

        assert first.status == ContentBriefStatus.READY.value
        assert second.status == ContentBriefStatus.READY.value
        assert first.id == content_brief_id
        assert first.source_creator_profile_baseline_id == baseline_id
        assert first.objective == "Keep fields"
        with pytest.raises(ContentBriefNotFoundError):
            await MarkContentBriefReady(SqlAlchemyContentBriefUnitOfWork()).execute(
                other_creator_id, content_brief_id
            )
        with pytest.raises(ContentBriefSourceBaselineNotFoundError):
            await CreateContentBrief(SqlAlchemyContentBriefUnitOfWork()).execute(
                other_creator_id, input_data(baseline_id)
            )

        async with SessionLocal() as session:
            persisted = await session.scalar(
                select(ContentBrief).where(ContentBrief.id == content_brief_id)
            )
        assert persisted is not None
        assert persisted.status == ContentBriefStatus.READY.value
        assert persisted.source_creator_profile_baseline_id == baseline_id
        assert persisted.objective == "Keep fields"
        assert persisted.created_at == created_at
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(ContentBrief).where(ContentBrief.creator_id == creator_id))
            await session.execute(
                delete(CreatorProfileBaseline).where(CreatorProfileBaseline.id == baseline_id)
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, other_creator_id]))
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_content_brief_publication_is_owned_and_concurrent_safe() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    creator_id, other_creator_id = uuid4(), uuid4()
    account_id, other_account_id = uuid4(), uuid4()
    baseline_id, content_brief_id, foreign_check_brief_id = uuid4(), uuid4(), uuid4()
    content_item_id, foreign_content_item_id, different_content_item_id = uuid4(), uuid4(), uuid4()
    now = datetime(2026, 9, 8, tzinfo=UTC)
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Published creator"),
                Creator(id=other_creator_id, display_name="Other published creator"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                SocialAccount(
                    id=account_id,
                    creator_id=creator_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=str(account_id),
                    raw_payload={},
                    fetched_at=now,
                ),
                SocialAccount(
                    id=other_account_id,
                    creator_id=other_creator_id,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=str(other_account_id),
                    raw_payload={},
                    fetched_at=now,
                ),
            ]
        )
        await session.flush()
        session.add(
            CreatorProfileBaseline(
                id=baseline_id,
                creator_id=creator_id,
                version=1,
                schema_version="2",
                evidence={"schema_version": "2", "metrics": []},
            )
        )
        session.add_all(
            [
                content_item(content_item_id, account_id, now),
                content_item(different_content_item_id, account_id, now),
                content_item(foreign_content_item_id, other_account_id, now),
                brief(content_brief_id, creator_id, baseline_id, "Publish fields", now),
                brief(foreign_check_brief_id, creator_id, baseline_id, "Foreign content", now),
            ]
        )
        await session.commit()
    try:
        await MarkContentBriefReady(SqlAlchemyContentBriefUnitOfWork()).execute(
            creator_id, content_brief_id
        )
        await MarkContentBriefReady(SqlAlchemyContentBriefUnitOfWork()).execute(
            creator_id, foreign_check_brief_id
        )
        first, second = await asyncio.gather(
            MarkContentBriefPublished(SqlAlchemyContentBriefUnitOfWork()).execute(
                creator_id, content_brief_id, content_item_id
            ),
            MarkContentBriefPublished(SqlAlchemyContentBriefUnitOfWork()).execute(
                creator_id, content_brief_id, content_item_id
            ),
        )

        assert first.status == ContentBriefStatus.PUBLISHED.value
        assert second.published_content_item_id == content_item_id
        assert first.objective == "Publish fields"
        with pytest.raises(ContentBriefPublicationConflictError):
            await MarkContentBriefPublished(SqlAlchemyContentBriefUnitOfWork()).execute(
                creator_id, content_brief_id, different_content_item_id
            )
        with pytest.raises(ContentBriefNotFoundError):
            await MarkContentBriefPublished(SqlAlchemyContentBriefUnitOfWork()).execute(
                creator_id, foreign_check_brief_id, foreign_content_item_id
            )
        with pytest.raises(ContentBriefNotFoundError):
            await MarkContentBriefPublished(SqlAlchemyContentBriefUnitOfWork()).execute(
                other_creator_id, content_brief_id, content_item_id
            )

        async with SessionLocal() as session:
            persisted = await session.scalar(
                select(ContentBrief).where(ContentBrief.id == content_brief_id)
            )
        assert persisted is not None
        assert persisted.status == ContentBriefStatus.PUBLISHED.value
        assert persisted.published_content_item_id == content_item_id
        assert persisted.source_creator_profile_baseline_id == baseline_id
        assert persisted.objective == "Publish fields"
        assert persisted.created_at == now
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentBrief).where(
                    ContentBrief.creator_id.in_([creator_id, other_creator_id])
                )
            )
            await session.execute(
                delete(ContentItem).where(
                    ContentItem.id.in_(
                        [content_item_id, foreign_content_item_id, different_content_item_id]
                    )
                )
            )
            await session.execute(
                delete(SocialAccount).where(SocialAccount.id.in_([account_id, other_account_id]))
            )
            await session.execute(
                delete(CreatorProfileBaseline).where(CreatorProfileBaseline.id == baseline_id)
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, other_creator_id]))
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_content_brief_ready_status_migration_downgrade_normalizes_rows(
    isolated_migration_db: MigrationDatabase,
) -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    creator_id, baseline_id, content_brief_id = uuid4(), uuid4(), uuid4()
    db = isolated_migration_db
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0009_content_brief_ready_status")
    async with db.sessions() as session:
        await session.execute(
            text("INSERT INTO creators (id, display_name) VALUES (:id, 'Ready migration')"),
            {"id": creator_id},
        )
        await session.execute(
            text(
                "INSERT INTO creator_profile_baselines "
                "(id, creator_id, version, schema_version, evidence) "
                'VALUES (:id, :creator, 1, \'2\', \'{"schema_version":"2","metrics":[]}\')'
            ),
            {"id": baseline_id, "creator": creator_id},
        )
        await session.execute(
            text(
                "INSERT INTO content_briefs (id, creator_id, source_creator_profile_baseline_id, "
                "status, objective, concept, hook, intended_content_format) "
                "VALUES (:id, :creator, :baseline, 'ready', "
                "'Migration objective', 'Migration concept', 'Migration hook', 'short_video')"
            ),
            {"id": content_brief_id, "creator": creator_id, "baseline": baseline_id},
        )
        await session.commit()
    try:
        with migration_url(db.url):
            command.downgrade(alembic_config(), "0008_content_brief")
        async with db.sessions() as session:
            status = await session.scalar(
                text("SELECT status FROM content_briefs WHERE id = :id"),
                {"id": content_brief_id},
            )
        assert status == ContentBriefStatus.DRAFT.value
    finally:
        with migration_url(db.url):
            command.upgrade(alembic_config(), "head")
        async with db.sessions() as session:
            restored = await session.scalar(
                select(ContentBrief).where(ContentBrief.id == content_brief_id)
            )
            assert restored is not None
            assert restored.status == ContentBriefStatus.DRAFT.value
            assert restored.published_content_item_id is None
            await session.execute(delete(ContentBrief).where(ContentBrief.id == content_brief_id))
            await session.execute(
                delete(CreatorProfileBaseline).where(CreatorProfileBaseline.id == baseline_id)
            )
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await db.engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_content_brief_published_migration_downgrade_normalizes_rows(
    isolated_migration_db: MigrationDatabase,
) -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    creator_id, account_id, baseline_id, content_item_id, content_brief_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    now = datetime(2026, 9, 8, tzinfo=UTC)
    db = isolated_migration_db
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0010_content_brief_published")
    async with db.sessions() as session:
        await insert_historical_content(
            session,
            creator_id=creator_id,
            account_id=account_id,
            item_id=content_item_id,
            fetched_at=now,
        )
        await session.execute(
            text(
                "INSERT INTO creator_profile_baselines "
                "(id, creator_id, version, schema_version, evidence) "
                'VALUES (:id, :creator, 1, \'2\', \'{"schema_version":"2","metrics":[]}\')'
            ),
            {"id": baseline_id, "creator": creator_id},
        )
        await session.execute(
            text(
                "INSERT INTO content_briefs (id, creator_id, source_creator_profile_baseline_id, "
                "status, objective, concept, hook, intended_content_format, "
                "published_content_item_id) "
                "VALUES (:id, :creator, :baseline, 'published', "
                "'Migration objective', 'Migration concept', 'Migration hook', "
                "'short_video', :item)"
            ),
            {
                "id": content_brief_id,
                "creator": creator_id,
                "baseline": baseline_id,
                "item": content_item_id,
            },
        )
        await session.commit()
    try:
        with migration_url(db.url):
            command.downgrade(alembic_config(), "0009_content_brief_ready_status")
        async with db.sessions() as session:
            row = (
                await session.execute(
                    text("SELECT status FROM content_briefs WHERE id = :id"),
                    {"id": content_brief_id},
                )
            ).one()
        assert row.status == ContentBriefStatus.READY.value
    finally:
        with migration_url(db.url):
            command.upgrade(alembic_config(), "head")
        async with db.sessions() as session:
            restored = await session.scalar(
                select(ContentBrief).where(ContentBrief.id == content_brief_id)
            )
            assert restored is not None
            assert restored.status == ContentBriefStatus.READY.value
            assert restored.published_content_item_id is None
            # The isolated database fixture drops the entire synthetic DB.
            # Row-by-row deletion would violate immutable legacy account lineage.
        await db.engine.dispose()


def content_item(
    content_item_id: UUID, social_account_id: UUID, fetched_at: datetime
) -> ContentItem:
    return ContentItem(
        id=content_item_id,
        social_account_id=social_account_id,
        platform=SocialPlatform.INSTAGRAM,
        external_content_id=str(content_item_id),
        kind=ContentKind.SHORT_VIDEO,
        raw_payload={},
        fetched_at=fetched_at,
    )
