from datetime import UTC, datetime
from os import environ
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete

from app.content.models import ContentItem  # noqa: F401 - registers the content_items FK target.
from app.creators.models import Creator, CreatorProfileBaseline
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.strategy_proposals import (
    SqlAlchemyStrategyProposalContentBriefReadRepository,
)
from app.planning.models import ContentBrief, CreatorStrategyProposal
from app.planning.strategy_proposals import (
    CreatorStrategyProposalNotFoundError,
    ListStrategyProposalContentBriefs,
)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_execution_feed_filters_owned_linked_briefs_and_orders_deterministically() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    # Register ContentBrief's nullable content-item FK target before mapper configuration.
    _ = ContentItem.__table__
    now = datetime(2026, 9, 10, tzinfo=UTC)
    creator_id, foreign_creator_id = uuid4(), uuid4()
    baseline_id, foreign_baseline_id = uuid4(), uuid4()
    proposal_id, empty_proposal_id, foreign_proposal_id = uuid4(), uuid4(), uuid4()
    older_id = UUID("11111111-1111-1111-1111-111111111111")
    newer_id = UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    unlinked_id, foreign_brief_id = uuid4(), uuid4()

    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Execution creator"),
                Creator(id=foreign_creator_id, display_name="Foreign execution creator"),
                baseline(baseline_id, creator_id),
                baseline(foreign_baseline_id, foreign_creator_id),
            ]
        )
        await session.flush()
        session.add_all(
            [
                proposal(proposal_id, creator_id, baseline_id, now),
                proposal(empty_proposal_id, creator_id, baseline_id, now),
                proposal(foreign_proposal_id, foreign_creator_id, foreign_baseline_id, now),
            ]
        )
        await session.flush()
        session.add_all(
            [
                brief(older_id, creator_id, baseline_id, proposal_id, now),
                brief(newer_id, creator_id, baseline_id, proposal_id, now),
                brief(unlinked_id, creator_id, baseline_id, None, now),
                brief(
                    foreign_brief_id,
                    foreign_creator_id,
                    foreign_baseline_id,
                    foreign_proposal_id,
                    now,
                ),
            ]
        )
        await session.commit()

    try:
        service = ListStrategyProposalContentBriefs(
            SqlAlchemyStrategyProposalContentBriefReadRepository()
        )

        linked = await service.execute(creator_id, proposal_id, limit=10)
        assert [item.id for item in linked] == [newer_id, older_id]
        assert all(item.source_strategy_proposal_id == proposal_id for item in linked)
        assert await service.execute(creator_id, empty_proposal_id) == ()
        with pytest.raises(CreatorStrategyProposalNotFoundError):
            await service.execute(foreign_creator_id, proposal_id)
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentBrief).where(
                    ContentBrief.id.in_([older_id, newer_id, unlinked_id, foreign_brief_id])
                )
            )
            await session.execute(
                delete(CreatorStrategyProposal).where(
                    CreatorStrategyProposal.id.in_(
                        [proposal_id, empty_proposal_id, foreign_proposal_id]
                    )
                )
            )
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


def baseline(baseline_id: UUID, creator_id: UUID) -> CreatorProfileBaseline:
    return CreatorProfileBaseline(
        id=baseline_id,
        creator_id=creator_id,
        version=1,
        schema_version="3",
        evidence={},
    )


def proposal(
    proposal_id: UUID,
    creator_id: UUID,
    baseline_id: UUID,
    created_at: datetime,
) -> CreatorStrategyProposal:
    return CreatorStrategyProposal(
        id=proposal_id,
        creator_id=creator_id,
        source_creator_profile_baseline_id=baseline_id,
        hypothesis="Use the hook.",
        recommended_action="Show the outcome.",
        created_at=created_at,
    )


def brief(
    brief_id: UUID,
    creator_id: UUID,
    baseline_id: UUID,
    proposal_id: UUID | None,
    created_at: datetime,
) -> ContentBrief:
    return ContentBrief(
        id=brief_id,
        creator_id=creator_id,
        source_creator_profile_baseline_id=baseline_id,
        source_strategy_proposal_id=proposal_id,
        objective="Objective",
        concept="Concept",
        hook="Hook",
        intended_content_format="short_video",
        created_at=created_at,
    )
