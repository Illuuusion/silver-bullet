from datetime import UTC, datetime
from os import environ
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select

from app.content.models import ContentItem, ContentKind
from app.creators.models import Creator, CreatorProfileBaseline
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.content_brief_outcome_learning_uow import (
    SqlAlchemyContentBriefOutcomeLearningUnitOfWork,
)
from app.infrastructure.persistence.content_brief_outcome_learnings import (
    SqlAlchemyContentBriefOutcomeLearningReadRepository,
)
from app.planning.content_brief_outcome_learnings import (
    ContentBriefOutcomeLearningNotFoundError,
    CreateContentBriefOutcomeLearning,
    CreateContentBriefOutcomeLearningInput,
    ListContentBriefOutcomeLearnings,
    ListCreatorOutcomeLearnings,
)
from app.planning.models import (
    ContentBrief,
    ContentBriefOutcomeLearning,
    ContentBriefOutcomeSnapshot,
    ContentBriefStatus,
)
from app.social.models import SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_outcome_learnings_are_owned_matched_and_deterministically_ordered() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 9, tzinfo=UTC)
    tied_created_at = datetime(2030, 1, 1, tzinfo=UTC)
    creator_id, foreign_creator_id = uuid4(), uuid4()
    account_id, content_id = uuid4(), uuid4()
    baseline_id, foreign_baseline_id = uuid4(), uuid4()
    brief_id, other_brief_id, foreign_brief_id = uuid4(), uuid4(), uuid4()
    snapshot_id, other_snapshot_id, foreign_snapshot_id = uuid4(), uuid4(), uuid4()
    older_id = UUID("11111111-1111-1111-1111-111111111111")
    newer_id = UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    foreign_learning_id = UUID("22222222-2222-2222-2222-222222222222")

    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Learning creator"),
                Creator(id=foreign_creator_id, display_name="Foreign learning creator"),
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
                content_brief(brief_id, creator_id, baseline_id, content_id, now),
                content_brief(other_brief_id, creator_id, baseline_id, content_id, now),
                content_brief(
                    foreign_brief_id,
                    foreign_creator_id,
                    foreign_baseline_id,
                    content_id,
                    now,
                ),
                outcome_snapshot(snapshot_id, creator_id, brief_id, content_id, now),
                outcome_snapshot(other_snapshot_id, creator_id, other_brief_id, content_id, now),
                outcome_snapshot(
                    foreign_snapshot_id,
                    foreign_creator_id,
                    foreign_brief_id,
                    content_id,
                    now,
                ),
            ]
        )
        await session.commit()

    try:
        create = CreateContentBriefOutcomeLearning(
            SqlAlchemyContentBriefOutcomeLearningUnitOfWork()
        )
        reader = ListContentBriefOutcomeLearnings(
            SqlAlchemyContentBriefOutcomeLearningReadRepository()
        )
        feed = ListCreatorOutcomeLearnings(SqlAlchemyContentBriefOutcomeLearningReadRepository())

        assert await reader.execute(creator_id, brief_id) == ()
        created = await create.execute(creator_id, brief_id, learning_input(snapshot_id))
        assert created.creator_id == creator_id
        assert created.outcome_snapshot_id == snapshot_id

        with pytest.raises(ContentBriefOutcomeLearningNotFoundError):
            await create.execute(creator_id, brief_id, learning_input(other_snapshot_id))
        with pytest.raises(ContentBriefOutcomeLearningNotFoundError):
            await create.execute(creator_id, brief_id, learning_input(foreign_snapshot_id))
        with pytest.raises(ContentBriefOutcomeLearningNotFoundError):
            await reader.execute(foreign_creator_id, brief_id)

        async with SessionLocal() as session:
            session.add_all(
                [
                    ContentBriefOutcomeLearning(
                        id=older_id,
                        creator_id=creator_id,
                        content_brief_id=brief_id,
                        outcome_snapshot_id=snapshot_id,
                        what_worked="Older",
                        what_to_change="Older",
                        created_at=tied_created_at,
                    ),
                    ContentBriefOutcomeLearning(
                        id=foreign_learning_id,
                        creator_id=foreign_creator_id,
                        content_brief_id=foreign_brief_id,
                        outcome_snapshot_id=foreign_snapshot_id,
                        what_worked="Foreign",
                        what_to_change="Foreign",
                        created_at=tied_created_at,
                    ),
                    ContentBriefOutcomeLearning(
                        id=newer_id,
                        creator_id=creator_id,
                        content_brief_id=brief_id,
                        outcome_snapshot_id=snapshot_id,
                        what_worked="Newer",
                        what_to_change="Newer",
                        created_at=tied_created_at,
                    ),
                ]
            )
            await session.commit()

        assert [learning.id for learning in await reader.execute(creator_id, brief_id, 2)] == [
            newer_id,
            older_id,
        ]
        assert [learning.id for learning in await feed.execute(creator_id, 2)] == [
            newer_id,
            older_id,
        ]
        assert [learning.id for learning in await feed.execute(foreign_creator_id, 10)] == [
            foreign_learning_id
        ]
        async with SessionLocal() as session:
            persisted = list(
                await session.scalars(
                    select(ContentBriefOutcomeLearning).where(
                        ContentBriefOutcomeLearning.content_brief_id == brief_id
                    )
                )
            )
        assert len(persisted) == 3
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentBriefOutcomeLearning).where(
                    ContentBriefOutcomeLearning.content_brief_id.in_(
                        [brief_id, other_brief_id, foreign_brief_id]
                    )
                )
            )
            await session.execute(
                delete(ContentBriefOutcomeSnapshot).where(
                    ContentBriefOutcomeSnapshot.id.in_(
                        [snapshot_id, other_snapshot_id, foreign_snapshot_id]
                    )
                )
            )
            await session.execute(
                delete(ContentBrief).where(
                    ContentBrief.id.in_([brief_id, other_brief_id, foreign_brief_id])
                )
            )
            await session.execute(delete(ContentItem).where(ContentItem.id == content_id))
            await session.execute(delete(SocialAccount).where(SocialAccount.id == account_id))
            await session.execute(
                delete(CreatorProfileBaseline).where(
                    CreatorProfileBaseline.id.in_([baseline_id, foreign_baseline_id])
                )
            )
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, foreign_creator_id]))
            )
            await session.commit()
        await engine.dispose()


def content_brief(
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
        published_content_item_id=content_id,
        status=ContentBriefStatus.PUBLISHED.value,
        objective="Objective",
        concept="Concept",
        hook="Hook",
        intended_content_format="short_video",
        created_at=now,
    )


def outcome_snapshot(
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


def learning_input(snapshot_id: UUID) -> CreateContentBriefOutcomeLearningInput:
    return CreateContentBriefOutcomeLearningInput(
        outcome_snapshot_id=snapshot_id,
        what_worked="The hook was specific.",
        what_to_change="Show the final result first.",
    )
