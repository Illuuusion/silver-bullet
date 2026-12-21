from datetime import UTC, datetime
from os import environ
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete

from app.content.models import ContentItem, ContentKind
from app.creators.models import Creator, CreatorProfileBaseline
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.content_brief_planning_context import (
    SqlAlchemyContentBriefPlanningContextReadRepository,
)
from app.planning.content_brief_planning_context import GetContentBriefPlanningContext
from app.planning.models import (
    ContentBrief,
    ContentBriefOutcomeLearning,
    ContentBriefOutcomeSnapshot,
    ContentBriefStatus,
    CreatorStrategyProposal,
)
from app.social.models import SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_planning_context_is_owned_nullable_and_rejects_inconsistent_lineage() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 9, tzinfo=UTC)
    creator_id, foreign_creator_id = uuid4(), uuid4()
    account_id, content_id = uuid4(), uuid4()
    baseline_id, foreign_baseline_id = uuid4(), uuid4()
    (
        source_brief_id,
        brief_id,
        no_learning_brief_id,
        foreign_brief_id,
        invalid_brief_id,
        foreign_proposal_brief_id,
        invalid_proposal_brief_id,
    ) = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    snapshot_id, learning_id = uuid4(), uuid4()
    proposal_id, foreign_proposal_id, inconsistent_proposal_id = uuid4(), uuid4(), uuid4()

    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Context creator"),
                Creator(id=foreign_creator_id, display_name="Foreign context creator"),
                CreatorProfileBaseline(
                    id=baseline_id,
                    creator_id=creator_id,
                    version=3,
                    schema_version="2",
                    evidence={},
                    created_at=now,
                ),
                CreatorProfileBaseline(
                    id=foreign_baseline_id,
                    creator_id=foreign_creator_id,
                    version=1,
                    schema_version="2",
                    evidence={},
                    created_at=now,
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
        session.add(content_brief(source_brief_id, creator_id, baseline_id, content_id, now))
        await session.flush()
        session.add(
            ContentBriefOutcomeSnapshot(
                id=snapshot_id,
                creator_id=creator_id,
                content_brief_id=source_brief_id,
                published_content_item_id=content_id,
                version=1,
                schema_version="1",
                evidence={"metrics": []},
                created_at=now,
            )
        )
        await session.flush()
        session.add(
            ContentBriefOutcomeLearning(
                id=learning_id,
                creator_id=creator_id,
                content_brief_id=source_brief_id,
                outcome_snapshot_id=snapshot_id,
                what_worked="Keep it concise.",
                what_to_change="Show the outcome earlier.",
                created_at=now,
            )
        )
        await session.flush()
        session.add_all(
            [
                CreatorStrategyProposal(
                    id=proposal_id,
                    creator_id=creator_id,
                    source_creator_profile_baseline_id=baseline_id,
                    source_outcome_learning_id=learning_id,
                    hypothesis="A direct opening improves retention.",
                    recommended_action="Open with the result.",
                    created_at=now,
                ),
                CreatorStrategyProposal(
                    id=foreign_proposal_id,
                    creator_id=foreign_creator_id,
                    source_creator_profile_baseline_id=foreign_baseline_id,
                    hypothesis="Foreign proposal.",
                    recommended_action="Ignore it.",
                    created_at=now,
                ),
                CreatorStrategyProposal(
                    id=inconsistent_proposal_id,
                    creator_id=creator_id,
                    source_creator_profile_baseline_id=foreign_baseline_id,
                    hypothesis="Invalid lineage.",
                    recommended_action="Never expose it.",
                    created_at=now,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                content_brief(
                    brief_id,
                    creator_id,
                    baseline_id,
                    content_id,
                    now,
                    learning_id,
                    proposal_id,
                ),
                content_brief(no_learning_brief_id, creator_id, baseline_id, content_id, now),
                content_brief(
                    foreign_brief_id,
                    foreign_creator_id,
                    foreign_baseline_id,
                    content_id,
                    now,
                ),
                content_brief(
                    invalid_brief_id,
                    creator_id,
                    foreign_baseline_id,
                    content_id,
                    now,
                ),
                content_brief(
                    foreign_proposal_brief_id,
                    creator_id,
                    baseline_id,
                    content_id,
                    now,
                    source_strategy_proposal_id=foreign_proposal_id,
                ),
                content_brief(
                    invalid_proposal_brief_id,
                    creator_id,
                    baseline_id,
                    content_id,
                    now,
                    source_strategy_proposal_id=inconsistent_proposal_id,
                ),
            ]
        )
        await session.commit()

    try:
        reader = GetContentBriefPlanningContext(
            SqlAlchemyContentBriefPlanningContextReadRepository()
        )
        owned = await reader.execute(creator_id, brief_id)
        assert owned.source_creator_profile_baseline.version == 3
        assert owned.source_outcome_learning is not None
        assert owned.source_outcome_learning.id == learning_id
        assert owned.source_strategy_proposal is not None
        assert owned.source_strategy_proposal.id == proposal_id
        assert owned.source_strategy_proposal.hypothesis == "A direct opening improves retention."
        no_learning = await reader.execute(creator_id, no_learning_brief_id)
        assert no_learning.source_outcome_learning is None
        assert no_learning.source_strategy_proposal is None
        assert await SqlAlchemyContentBriefPlanningContextReadRepository().get_for_creator(
            foreign_creator_id, brief_id
        ) is None
        assert await SqlAlchemyContentBriefPlanningContextReadRepository().get_for_creator(
            creator_id, invalid_brief_id
        ) is None
        assert await SqlAlchemyContentBriefPlanningContextReadRepository().get_for_creator(
            creator_id, foreign_proposal_brief_id
        ) is None
        assert await SqlAlchemyContentBriefPlanningContextReadRepository().get_for_creator(
            creator_id, invalid_proposal_brief_id
        ) is None
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentBrief).where(
                    ContentBrief.id.in_(
                        [
                            brief_id,
                            no_learning_brief_id,
                            foreign_brief_id,
                            invalid_brief_id,
                            foreign_proposal_brief_id,
                            invalid_proposal_brief_id,
                        ]
                    )
                )
            )
            await session.execute(
                delete(CreatorStrategyProposal).where(
                    CreatorStrategyProposal.id.in_(
                        [proposal_id, foreign_proposal_id, inconsistent_proposal_id]
                    )
                )
            )
            await session.execute(
                delete(ContentBriefOutcomeLearning).where(
                    ContentBriefOutcomeLearning.id == learning_id
                )
            )
            await session.execute(
                delete(ContentBriefOutcomeSnapshot).where(
                    ContentBriefOutcomeSnapshot.id == snapshot_id
                )
            )
            await session.execute(delete(ContentBrief).where(ContentBrief.id == source_brief_id))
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
    created_at: datetime,
    source_outcome_learning_id: UUID | None = None,
    source_strategy_proposal_id: UUID | None = None,
) -> ContentBrief:
    return ContentBrief(
        id=brief_id,
        creator_id=creator_id,
        source_creator_profile_baseline_id=baseline_id,
        source_outcome_learning_id=source_outcome_learning_id,
        source_strategy_proposal_id=source_strategy_proposal_id,
        published_content_item_id=content_id,
        status=ContentBriefStatus.PUBLISHED.value,
        objective="Objective",
        concept="Concept",
        hook="Hook",
        intended_content_format="short_video",
        created_at=created_at,
    )
