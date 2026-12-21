from datetime import UTC, datetime
from decimal import Decimal
from os import environ
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete

from app.content.models import ContentItem, ContentKind
from app.creators.models import Creator, CreatorProfileBaseline
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.strategy_proposals import (
    SqlAlchemyStrategyProposalOutcomeSnapshotReadRepository,
)
from app.planning.models import (
    ContentBrief,
    ContentBriefOutcomeSnapshot,
    ContentBriefStatus,
    CreatorStrategyProposal,
)
from app.planning.strategy_proposals import (
    CreatorStrategyProposalNotFoundError,
    ListStrategyProposalOutcomeSnapshots,
)
from app.social.models import SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_outcome_feed_returns_only_latest_owned_linked_published_snapshots() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 10, tzinfo=UTC)
    creator_id, foreign_creator_id = uuid4(), uuid4()
    baseline_id, foreign_baseline_id = uuid4(), uuid4()
    proposal_id, empty_proposal_id, foreign_proposal_id = uuid4(), uuid4(), uuid4()
    account_id, foreign_account_id = uuid4(), uuid4()
    high_brief_id = UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    low_brief_id = UUID("11111111-1111-1111-1111-111111111111")
    draft_brief_id, ready_brief_id, no_snapshot_brief_id, unlinked_brief_id, foreign_brief_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    content_ids = [uuid4() for _ in range(7)]
    snapshot_ids = [uuid4() for _ in range(7)]

    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="Outcome creator"),
                Creator(id=foreign_creator_id, display_name="Foreign outcome creator"),
                baseline(baseline_id, creator_id),
                baseline(foreign_baseline_id, foreign_creator_id),
                account(account_id, creator_id, now),
                account(foreign_account_id, foreign_creator_id, now),
            ]
        )
        await session.flush()
        session.add_all(
            [
                proposal(proposal_id, creator_id, baseline_id, now),
                proposal(empty_proposal_id, creator_id, baseline_id, now),
                proposal(foreign_proposal_id, foreign_creator_id, foreign_baseline_id, now),
                *[content(content_id, account_id, now) for content_id in content_ids[:6]],
                content(content_ids[6], foreign_account_id, now),
            ]
        )
        await session.flush()
        session.add_all(
            [
                brief(
                    high_brief_id,
                    creator_id,
                    baseline_id,
                    proposal_id,
                    content_ids[0],
                    ContentBriefStatus.PUBLISHED,
                    now,
                ),
                brief(
                    low_brief_id,
                    creator_id,
                    baseline_id,
                    proposal_id,
                    content_ids[1],
                    ContentBriefStatus.PUBLISHED,
                    now,
                ),
                brief(
                    draft_brief_id,
                    creator_id,
                    baseline_id,
                    proposal_id,
                    content_ids[2],
                    ContentBriefStatus.DRAFT,
                    now,
                ),
                brief(
                    ready_brief_id,
                    creator_id,
                    baseline_id,
                    proposal_id,
                    content_ids[3],
                    ContentBriefStatus.READY,
                    now,
                ),
                brief(
                    no_snapshot_brief_id,
                    creator_id,
                    baseline_id,
                    proposal_id,
                    content_ids[4],
                    ContentBriefStatus.PUBLISHED,
                    now,
                ),
                brief(
                    unlinked_brief_id,
                    creator_id,
                    baseline_id,
                    None,
                    content_ids[5],
                    ContentBriefStatus.PUBLISHED,
                    now,
                ),
                brief(
                    foreign_brief_id,
                    foreign_creator_id,
                    foreign_baseline_id,
                    foreign_proposal_id,
                    content_ids[6],
                    ContentBriefStatus.PUBLISHED,
                    now,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                snapshot(snapshot_ids[0], creator_id, high_brief_id, content_ids[0], 1, now),
                snapshot(snapshot_ids[1], creator_id, high_brief_id, content_ids[0], 2, now),
                snapshot(snapshot_ids[2], creator_id, low_brief_id, content_ids[1], 1, now),
                snapshot(snapshot_ids[3], creator_id, draft_brief_id, content_ids[2], 1, now),
                snapshot(snapshot_ids[4], creator_id, ready_brief_id, content_ids[3], 1, now),
                snapshot(snapshot_ids[5], creator_id, unlinked_brief_id, content_ids[5], 1, now),
                snapshot(
                    snapshot_ids[6], foreign_creator_id, foreign_brief_id, content_ids[6], 1, now
                ),
            ]
        )
        await session.commit()

    try:
        service = ListStrategyProposalOutcomeSnapshots(
            SqlAlchemyStrategyProposalOutcomeSnapshotReadRepository()
        )
        outcomes = await service.execute(creator_id, proposal_id, limit=10)

        assert [(item.content_brief_id, item.snapshot.version) for item in outcomes] == [
            (high_brief_id, 2),
            (low_brief_id, 1),
        ]
        assert outcomes[0].snapshot.id == snapshot_ids[1]
        assert outcomes[0].snapshot.metrics[0].metric_name == "views"
        assert outcomes[0].snapshot.metrics[0].first_value == Decimal("10.125")
        assert outcomes[0].snapshot.metrics[0].latest_value == Decimal("12.875")
        assert await service.execute(creator_id, empty_proposal_id) == ()
        with pytest.raises(CreatorStrategyProposalNotFoundError):
            await service.execute(foreign_creator_id, proposal_id)
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(ContentBriefOutcomeSnapshot).where(
                    ContentBriefOutcomeSnapshot.id.in_(snapshot_ids)
                )
            )
            await session.execute(
                delete(ContentBrief).where(
                    ContentBrief.id.in_(
                        [
                            high_brief_id,
                            low_brief_id,
                            draft_brief_id,
                            ready_brief_id,
                            no_snapshot_brief_id,
                            unlinked_brief_id,
                            foreign_brief_id,
                        ]
                    )
                )
            )
            await session.execute(delete(ContentItem).where(ContentItem.id.in_(content_ids)))
            await session.execute(
                delete(SocialAccount).where(SocialAccount.id.in_([account_id, foreign_account_id]))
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
        id=baseline_id, creator_id=creator_id, version=1, schema_version="1", evidence={}
    )


def proposal(
    proposal_id: UUID, creator_id: UUID, baseline_id: UUID, now: datetime
) -> CreatorStrategyProposal:
    return CreatorStrategyProposal(
        id=proposal_id,
        creator_id=creator_id,
        source_creator_profile_baseline_id=baseline_id,
        hypothesis="Hypothesis",
        recommended_action="Action",
        created_at=now,
    )


def account(account_id: UUID, creator_id: UUID, now: datetime) -> SocialAccount:
    return SocialAccount(
        id=account_id,
        creator_id=creator_id,
        platform=SocialPlatform.INSTAGRAM,
        external_account_id=str(account_id),
        raw_payload={},
        fetched_at=now,
    )


def content(content_id: UUID, account_id: UUID, now: datetime) -> ContentItem:
    return ContentItem(
        id=content_id,
        social_account_id=account_id,
        platform=SocialPlatform.INSTAGRAM,
        external_content_id=str(content_id),
        kind=ContentKind.SHORT_VIDEO,
        raw_payload={},
        fetched_at=now,
    )


def brief(
    brief_id: UUID,
    creator_id: UUID,
    baseline_id: UUID,
    proposal_id: UUID | None,
    content_id: UUID,
    status: ContentBriefStatus,
    now: datetime,
) -> ContentBrief:
    return ContentBrief(
        id=brief_id,
        creator_id=creator_id,
        source_creator_profile_baseline_id=baseline_id,
        source_strategy_proposal_id=proposal_id,
        published_content_item_id=content_id,
        status=status.value,
        objective="Objective",
        concept="Concept",
        hook="Hook",
        intended_content_format="short_video",
        created_at=now,
    )


def snapshot(
    snapshot_id: UUID,
    creator_id: UUID,
    brief_id: UUID,
    content_id: UUID,
    version: int,
    now: datetime,
) -> ContentBriefOutcomeSnapshot:
    return ContentBriefOutcomeSnapshot(
        id=snapshot_id,
        creator_id=creator_id,
        content_brief_id=brief_id,
        published_content_item_id=content_id,
        version=version,
        schema_version="1",
        evidence={
            "metrics": [
                {
                    "metric_name": "views",
                    "first_value": "10.125",
                    "first_observed_at": now.isoformat(),
                    "latest_value": "12.875",
                    "latest_observed_at": now.isoformat(),
                    "absolute_change": "2.750",
                    "observation_count": 2,
                }
            ]
        },
        created_at=now,
    )
