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
    ContentBriefLineageMismatchError,
    ContentBriefSourceBaselineNotFoundError,
    CreateContentBrief,
    CreateContentBriefInput,
    ListContentBriefs,
)
from app.planning.models import (
    ContentBrief,
    ContentBriefOutcomeLearning,
    ContentBriefOutcomeSnapshot,
    ContentBriefStatus,
    CreatorStrategyProposal,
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
async def test_content_brief_source_lineage_is_owned_nullable_and_durable() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 9, tzinfo=UTC)
    creator_id, foreign_creator_id = uuid4(), uuid4()
    baseline_id, alternate_baseline_id, foreign_baseline_id = uuid4(), uuid4(), uuid4()
    source_brief_id, foreign_brief_id = uuid4(), uuid4()
    source_snapshot_id, foreign_snapshot_id = uuid4(), uuid4()
    source_learning_id, alternate_learning_id, foreign_learning_id = uuid4(), uuid4(), uuid4()
    source_proposal_id, baseline_only_proposal_id, foreign_proposal_id = uuid4(), uuid4(), uuid4()
    account_id, content_id = uuid4(), uuid4()
    created_brief_ids: list[UUID] = []

    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Lineage creator"),
                Creator(id=foreign_creator_id, display_name="Foreign lineage creator"),
                CreatorProfileBaseline(
                    id=baseline_id,
                    creator_id=creator_id,
                    version=1,
                    schema_version="2",
                    evidence={},
                ),
                CreatorProfileBaseline(
                    id=foreign_baseline_id,
                    creator_id=foreign_creator_id,
                    version=1,
                    schema_version="2",
                    evidence={},
                ),
                CreatorProfileBaseline(
                    id=alternate_baseline_id,
                    creator_id=creator_id,
                    version=2,
                    schema_version="2",
                    evidence={},
                ),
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
        session.add(
            ContentItem(
                id=content_id,
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(content_id),
                kind=ContentKind.SHORT_VIDEO,
                raw_payload={},
                fetched_at=now,
            )
        )
        session.add_all(
            [
                brief(
                    source_brief_id,
                    creator_id,
                    baseline_id,
                    content_id,
                    now,
                ),
                brief(
                    foreign_brief_id,
                    foreign_creator_id,
                    foreign_baseline_id,
                    content_id,
                    now,
                ),
                snapshot(source_snapshot_id, creator_id, source_brief_id, content_id, now),
                snapshot(
                    foreign_snapshot_id,
                    foreign_creator_id,
                    foreign_brief_id,
                    content_id,
                    now,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                learning(
                    source_learning_id,
                    creator_id,
                    source_brief_id,
                    source_snapshot_id,
                    now,
                ),
                learning(
                    alternate_learning_id,
                    creator_id,
                    source_brief_id,
                    source_snapshot_id,
                    now,
                ),
                learning(
                    foreign_learning_id,
                    foreign_creator_id,
                    foreign_brief_id,
                    foreign_snapshot_id,
                    now,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                CreatorStrategyProposal(
                    id=source_proposal_id,
                    creator_id=creator_id,
                    source_creator_profile_baseline_id=baseline_id,
                    source_outcome_learning_id=source_learning_id,
                    hypothesis="Own the opening",
                    recommended_action="State the outcome first",
                    created_at=now,
                ),
                CreatorStrategyProposal(
                    id=baseline_only_proposal_id,
                    creator_id=creator_id,
                    source_creator_profile_baseline_id=baseline_id,
                    source_outcome_learning_id=None,
                    hypothesis="Baseline only",
                    recommended_action="Use the baseline",
                    created_at=now,
                ),
                CreatorStrategyProposal(
                    id=foreign_proposal_id,
                    creator_id=foreign_creator_id,
                    source_creator_profile_baseline_id=foreign_baseline_id,
                    source_outcome_learning_id=foreign_learning_id,
                    hypothesis="Foreign",
                    recommended_action="Foreign",
                    created_at=now,
                ),
            ]
        )
        await session.commit()

    try:
        creator = CreateContentBrief(SqlAlchemyContentBriefUnitOfWork())
        linked = await creator.execute(
            creator_id,
            input_data(baseline_id, source_learning_id, source_proposal_id),
        )
        created_brief_ids.append(linked.id)
        legacy = await CreateContentBrief(SqlAlchemyContentBriefUnitOfWork()).execute(
            creator_id,
            input_data(baseline_id),
        )
        created_brief_ids.append(legacy.id)
        for rejected_input in (
            input_data(alternate_baseline_id, source_learning_id, source_proposal_id),
            input_data(baseline_id, alternate_learning_id, source_proposal_id),
            input_data(baseline_id, source_learning_id, baseline_only_proposal_id),
        ):
            with pytest.raises(ContentBriefLineageMismatchError):
                await CreateContentBrief(SqlAlchemyContentBriefUnitOfWork()).execute(
                    creator_id,
                    rejected_input,
                )
        with pytest.raises(ContentBriefSourceBaselineNotFoundError):
            await CreateContentBrief(SqlAlchemyContentBriefUnitOfWork()).execute(
                creator_id,
                input_data(baseline_id, foreign_learning_id),
            )
        with pytest.raises(ContentBriefSourceBaselineNotFoundError):
            await CreateContentBrief(SqlAlchemyContentBriefUnitOfWork()).execute(
                creator_id,
                input_data(baseline_id, source_learning_id, foreign_proposal_id),
            )
        with pytest.raises(ContentBriefSourceBaselineNotFoundError):
            await CreateContentBrief(SqlAlchemyContentBriefUnitOfWork()).execute(
                creator_id,
                input_data(baseline_id, source_learning_id, uuid4()),
            )

        assert linked.source_outcome_learning_id == source_learning_id
        assert linked.source_strategy_proposal_id == source_proposal_id
        assert legacy.source_outcome_learning_id is None
        assert legacy.source_strategy_proposal_id is None
        listed = await ListContentBriefs(SqlAlchemyContentBriefReadRepository()).execute(
            creator_id,
            limit=10,
        )
        assert {item.id for item in listed} >= {linked.id, legacy.id}
        async with SessionLocal() as session:
            persisted = await session.scalar(
                select(ContentBrief).where(ContentBrief.id == linked.id)
            )
        assert persisted is not None
        assert persisted.source_outcome_learning_id == source_learning_id
        assert persisted.source_strategy_proposal_id == source_proposal_id
        async with SessionLocal() as session:
            persisted_ids = list(
                await session.scalars(
                    select(ContentBrief.id).where(ContentBrief.creator_id == creator_id)
                )
            )
        assert set(persisted_ids) == {source_brief_id, linked.id, legacy.id}
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentBrief).where(ContentBrief.id.in_(created_brief_ids))
            )
            await session.execute(
                delete(CreatorStrategyProposal).where(
                    CreatorStrategyProposal.id.in_(
                        [source_proposal_id, baseline_only_proposal_id, foreign_proposal_id]
                    )
                )
            )
            await session.execute(
                delete(ContentBriefOutcomeLearning).where(
                    ContentBriefOutcomeLearning.id.in_(
                        [source_learning_id, alternate_learning_id, foreign_learning_id]
                    )
                )
            )
            await session.execute(
                delete(ContentBriefOutcomeSnapshot).where(
                    ContentBriefOutcomeSnapshot.id.in_([source_snapshot_id, foreign_snapshot_id])
                )
            )
            await session.execute(
                delete(ContentBrief).where(ContentBrief.id.in_([source_brief_id, foreign_brief_id]))
            )
            await session.execute(delete(ContentItem).where(ContentItem.id == content_id))
            await session.execute(delete(SocialAccount).where(SocialAccount.id == account_id))
            await session.execute(
                delete(CreatorProfileBaseline).where(
                    CreatorProfileBaseline.id.in_(
                        [baseline_id, alternate_baseline_id, foreign_baseline_id]
                    )
                )
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, foreign_creator_id]))
            )
            await session.commit()
        await engine.dispose()


def input_data(
    baseline_id: UUID,
    source_outcome_learning_id: UUID | None = None,
    source_strategy_proposal_id: UUID | None = None,
) -> CreateContentBriefInput:
    return CreateContentBriefInput(
        source_creator_profile_baseline_id=baseline_id,
        source_outcome_learning_id=source_outcome_learning_id,
        source_strategy_proposal_id=source_strategy_proposal_id,
        objective="Use the learning",
        concept="New concept",
        hook="New hook",
        intended_content_format="short_video",
    )


def brief(
    brief_id: UUID,
    creator_id: UUID,
    baseline_id: UUID,
    content_id: UUID,
    now: datetime,
) -> ContentBrief:
    return ContentBrief(
        id=brief_id,
        creator_id=creator_id,
        source_creator_profile_baseline_id=baseline_id,
        source_outcome_learning_id=None,
        source_strategy_proposal_id=None,
        published_content_item_id=content_id,
        status=ContentBriefStatus.PUBLISHED.value,
        objective="Source",
        concept="Source",
        hook="Source",
        intended_content_format="short_video",
        created_at=now,
    )


def snapshot(
    snapshot_id: UUID,
    creator_id: UUID,
    brief_id: UUID,
    content_id: UUID,
    now: datetime,
) -> ContentBriefOutcomeSnapshot:
    return ContentBriefOutcomeSnapshot(
        id=snapshot_id,
        creator_id=creator_id,
        content_brief_id=brief_id,
        published_content_item_id=content_id,
        version=1,
        schema_version="1",
        evidence={"metrics": []},
        created_at=now,
    )


def learning(
    learning_id: UUID,
    creator_id: UUID,
    brief_id: UUID,
    snapshot_id: UUID,
    now: datetime,
) -> ContentBriefOutcomeLearning:
    return ContentBriefOutcomeLearning(
        id=learning_id,
        creator_id=creator_id,
        content_brief_id=brief_id,
        outcome_snapshot_id=snapshot_id,
        what_worked="Specific hook",
        what_to_change="Move outcome earlier",
        created_at=now,
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_source_learning_migration_round_trip_restores_nullable_column(
    isolated_migration_db: MigrationDatabase,
) -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    db = isolated_migration_db
    await db.engine.dispose()
    try:
        with migration_url(db.url):
            command.downgrade(alembic_config(), "0012_brief_outcome_learning")
        async with db.sessions() as session:
            downgraded_column = await session.scalar(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'content_briefs' "
                    "AND column_name = 'source_outcome_learning_id'"
                )
            )
        assert downgraded_column is None
    finally:
        with migration_url(db.url):
            command.upgrade(alembic_config(), "head")
        async with db.sessions() as session:
            restored_column = await session.scalar(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'content_briefs' "
                    "AND column_name = 'source_outcome_learning_id'"
                )
            )
        assert restored_column == "source_outcome_learning_id"
        await db.engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_source_strategy_proposal_migration_round_trip_restores_nullable_column(
    isolated_migration_db: MigrationDatabase,
) -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    db = isolated_migration_db
    await db.engine.dispose()
    try:
        with migration_url(db.url):
            command.downgrade(alembic_config(), "0014_creator_strategy_proposal")
        async with db.sessions() as session:
            downgraded_column = await session.scalar(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'content_briefs' "
                    "AND column_name = 'source_strategy_proposal_id'"
                )
            )
        assert downgraded_column is None
    finally:
        with migration_url(db.url):
            command.upgrade(alembic_config(), "head")
        async with db.sessions() as session:
            restored_column = await session.scalar(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'content_briefs' "
                    "AND column_name = 'source_strategy_proposal_id'"
                )
            )
        assert restored_column == "source_strategy_proposal_id"
        await db.engine.dispose()
