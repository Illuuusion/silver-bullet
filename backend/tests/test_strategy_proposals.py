from datetime import UTC, datetime
from decimal import Decimal
from types import TracebackType
from uuid import UUID

import pytest

from app.analytics.creator_profile_baselines import CreatorProfileBaseline
from app.infrastructure.persistence.strategy_proposals import proposal_evidence_from_profile
from app.planning.strategy_proposals import (
    CreateCreatorStrategyProposal,
    CreateCreatorStrategyProposalInput,
    CreatorStrategyProposal,
    CreatorStrategyProposalNotFoundError,
    CreatorStrategyProposalValidationError,
    ListCreatorStrategyProposals,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
NOW = datetime(2026, 9, 9, tzinfo=UTC)


class Repository:
    def __init__(self) -> None:
        self.result: CreatorStrategyProposal | None = proposal()
        self.items: tuple[CreatorStrategyProposal, ...] = ()
        self.calls: list[tuple[UUID, int]] = []
        self.create_calls: list[tuple[UUID, CreateCreatorStrategyProposalInput]] = []

    async def create(
        self, creator_id: UUID, data: CreateCreatorStrategyProposalInput
    ) -> CreatorStrategyProposal | None:
        self.create_calls.append((creator_id, data))
        return self.result

    async def list_for_creator(
        self, creator_id: UUID, limit: int
    ) -> tuple[CreatorStrategyProposal, ...]:
        self.calls.append((creator_id, limit))
        return self.items


class Uow:
    def __init__(self, repository: Repository) -> None:
        self.strategy_proposals = repository
        self.entered = False
        self.commits = 0

    async def __aenter__(self) -> "Uow":
        self.entered = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1


@pytest.mark.asyncio
async def test_create_enters_once_persists_exact_input_and_commits() -> None:
    uow = Uow(Repository())
    service = CreateCreatorStrategyProposal(uow)
    input_data = data(source_outcome_learning_id=UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727"))
    result = await service.execute(CREATOR_ID, input_data)
    assert result.id == proposal().id
    assert uow.entered and uow.commits == 1
    assert uow.strategy_proposals.create_calls == [(CREATOR_ID, input_data)]


@pytest.mark.asyncio
async def test_create_baseline_only_persists_exact_input_and_commits_once() -> None:
    repository = Repository()
    uow = Uow(repository)
    input_data = data()

    result = await CreateCreatorStrategyProposal(uow).execute(CREATOR_ID, input_data)

    assert result.source_outcome_learning_id is None
    assert repository.create_calls == [(CREATOR_ID, input_data)]
    assert uow.commits == 1


@pytest.mark.asyncio
async def test_invalid_input_does_not_enter_uow_or_create() -> None:
    repository, uow = Repository(), Uow(Repository())
    service = CreateCreatorStrategyProposal(uow)
    for input_data in (data(hypothesis=""), data(recommended_action="x" * 1001)):
        with pytest.raises(CreatorStrategyProposalValidationError):
            await service.execute(CREATOR_ID, input_data)
    assert not uow.entered and repository.create_calls == []


@pytest.mark.asyncio
async def test_not_found_empty_list_and_limits() -> None:
    repository, uow = Repository(), Uow(Repository())
    uow.strategy_proposals.result = None
    with pytest.raises(CreatorStrategyProposalNotFoundError):
        await CreateCreatorStrategyProposal(uow).execute(CREATOR_ID, data())
    listing = ListCreatorStrategyProposals(repository)
    assert await listing.execute(CREATOR_ID) == ()
    with pytest.raises(CreatorStrategyProposalValidationError):
        await listing.execute(CREATOR_ID, 0)
    assert repository.calls == [(CREATOR_ID, 25)]


def data(
    hypothesis: str = "Test",
    recommended_action: str = "Act",
    source_outcome_learning_id: UUID | None = None,
) -> CreateCreatorStrategyProposalInput:
    return CreateCreatorStrategyProposalInput(
        UUID("be63f830-cb39-4513-a1a1-04894b32888c"),
        hypothesis,
        recommended_action,
        source_outcome_learning_id,
    )


def proposal() -> CreatorStrategyProposal:
    return CreatorStrategyProposal(
        UUID("eaafba1a-65da-4431-84c0-82b3b4551d30"),
        CREATOR_ID,
        UUID("be63f830-cb39-4513-a1a1-04894b32888c"),
        None,
        "Test",
        "Act",
        NOW,
    )


def test_legacy_profile_metric_changes_are_excluded_from_new_proposal_evidence() -> None:
    profile = profile_baseline(
        "6",
        {
            "schema_version": "6",
            "metrics": [
                {
                    "metric_name": "views",
                    "first_value": "10000",
                    "first_observed_at": "2026-09-08T00:00:00+00:00",
                    "latest_value": "80000",
                    "latest_observed_at": "2026-09-09T00:00:00+00:00",
                    "absolute_change": "70000",
                    "contributing_content_count": 2,
                    "observation_count": 3,
                }
            ],
            "content_feature_evidence": safe_content_feature_evidence(),
        },
    )

    evidence = proposal_evidence_from_profile(profile)

    assert evidence.metrics == ()
    assert evidence.metric_distributions == ()
    assert evidence.content_feature_evidence is not None


def test_v7_profile_metric_distributions_project_to_new_proposal_evidence() -> None:
    profile = profile_baseline(
        "7",
        {
            "schema_version": "7",
            "metric_distributions": [
                {
                    "metric_name": "views",
                    "minimum_value": "10000",
                    "median_value": "45000",
                    "maximum_value": "80000",
                    "earliest_observed_at": "2026-09-08T00:00:00+00:00",
                    "latest_observed_at": "2026-09-09T00:00:00+00:00",
                    "contributing_content_count": 2,
                    "observation_count": 3,
                }
            ],
            "content_feature_evidence": safe_content_feature_evidence(),
        },
    )

    evidence = proposal_evidence_from_profile(profile)

    assert evidence.metrics == ()
    assert evidence.metric_distributions[0].median_value == Decimal("45000")
    assert evidence.content_feature_evidence is not None


def profile_baseline(schema_version: str, evidence: dict[str, object]) -> CreatorProfileBaseline:
    return CreatorProfileBaseline(
        id=UUID("be63f830-cb39-4513-a1a1-04894b32888c"),
        creator_id=CREATOR_ID,
        version=1,
        schema_version=schema_version,
        evidence=evidence,
        created_at=NOW,
    )


def safe_content_feature_evidence() -> dict[str, object]:
    return {
        "content_items_covered": 0,
        "caption_present_content_count": 0,
        "caption_characters_total": 0,
        "hashtag_total": 0,
        "mention_total": 0,
        "duration_present_content_count": 0,
        "published_at_present_content_count": 0,
        "sources": [],
    }
