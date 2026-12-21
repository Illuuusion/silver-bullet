"""Provider-neutral immutable creator strategy proposal use cases."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from types import TracebackType
from typing import Literal, Protocol, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.analytics.strategic_signals import StrategicSignal
from app.planning.content_brief_outcome_learnings import ContentBriefOutcomeLearning
from app.planning.content_brief_outcome_snapshots import ContentBriefOutcomeSnapshot

MAX_STRATEGY_PROPOSALS_PAGE_SIZE = 100


class StrategyProposalEvidenceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class StrategyProposalSourceProfileEvidence(StrategyProposalEvidenceModel):
    id: UUID
    version: int
    schema_version: str
    created_at: datetime


class StrategyProposalMetricEvidence(StrategyProposalEvidenceModel):
    metric_name: str
    first_value: Decimal
    first_observed_at: datetime
    latest_value: Decimal
    latest_observed_at: datetime
    absolute_change: Decimal
    contributing_content_count: int
    observation_count: int


class StrategyProposalMetricDistributionEvidence(StrategyProposalEvidenceModel):
    metric_name: str
    minimum_value: Decimal
    median_value: Decimal
    maximum_value: Decimal
    earliest_observed_at: datetime
    latest_observed_at: datetime
    contributing_content_count: int
    observation_count: int


class StrategyProposalContentFeatureSourceEvidence(StrategyProposalEvidenceModel):
    content_item_id: UUID
    baseline_id: UUID
    version: int
    schema_version: str


class StrategyProposalContentFeatureEvidence(StrategyProposalEvidenceModel):
    content_items_covered: int
    caption_present_content_count: int
    caption_characters_total: int
    hashtag_total: int
    mention_total: int
    duration_present_content_count: int
    published_at_present_content_count: int
    sources: tuple[StrategyProposalContentFeatureSourceEvidence, ...]


class StrategyProposalContentUnderstandingEvidence(StrategyProposalEvidenceModel):
    creator_owned_content_item_count: int
    content_items_with_feature_baseline_count: int
    content_items_with_schema_v2_feature_evidence_count: int
    content_items_considered_count: int
    transcript_evidence_content_count: int
    transcript_evidence_content_ratio: Decimal | None
    visual_evidence_content_count: int
    visual_evidence_content_ratio: Decimal | None
    median_transcript_count: Decimal | None
    median_transcript_character_count_total: Decimal | None
    median_transcript_non_whitespace_character_count_total: Decimal | None
    median_transcript_line_count_total: Decimal | None
    median_transcript_whitespace_delimited_token_count_total: Decimal | None
    median_visual_observation_count: Decimal | None
    median_visual_contributing_media_asset_count: Decimal | None
    median_visual_observation_kind_count: Decimal | None


class StrategyProposalOutcomeLearningEvidenceItem(StrategyProposalEvidenceModel):
    learning_id: UUID
    content_brief_id: UUID
    outcome_snapshot_id: UUID
    what_worked: str
    what_to_change: str
    created_at: datetime


class StrategyProposalOutcomeLearningEvidence(StrategyProposalEvidenceModel):
    total_count: int
    latest: tuple[StrategyProposalOutcomeLearningEvidenceItem, ...]


class StrategyProposalEvidence(StrategyProposalEvidenceModel):
    schema_version: Literal["2"]
    source_creator_profile_baseline: StrategyProposalSourceProfileEvidence
    metrics: tuple[StrategyProposalMetricEvidence, ...] = Field(default_factory=tuple)
    metric_distributions: tuple[StrategyProposalMetricDistributionEvidence, ...] = Field(
        default_factory=tuple
    )
    content_feature_evidence: StrategyProposalContentFeatureEvidence | None = None
    content_understanding_evidence: StrategyProposalContentUnderstandingEvidence | None = None
    outcome_learning_evidence: StrategyProposalOutcomeLearningEvidence | None = None
    strategic_signals: tuple[StrategicSignal, ...] = Field(default_factory=tuple)


@dataclass(frozen=True)
class CreateCreatorStrategyProposalInput:
    source_creator_profile_baseline_id: UUID
    hypothesis: str
    recommended_action: str
    source_outcome_learning_id: UUID | None = None


@dataclass(frozen=True)
class CreatorStrategyProposal:
    id: UUID
    creator_id: UUID
    source_creator_profile_baseline_id: UUID
    source_outcome_learning_id: UUID | None
    hypothesis: str
    recommended_action: str
    created_at: datetime
    evidence: StrategyProposalEvidence | None = None


class CreatorStrategyProposalNotFoundError(Exception):
    pass


class CreatorStrategyProposalValidationError(Exception):
    pass


class CreatorStrategyProposalRepository(Protocol):
    async def create(
        self, creator_id: UUID, data: CreateCreatorStrategyProposalInput
    ) -> CreatorStrategyProposal | None: ...


class CreatorStrategyProposalReadRepository(Protocol):
    async def list_for_creator(
        self, creator_id: UUID, limit: int
    ) -> tuple[CreatorStrategyProposal, ...]: ...


@dataclass(frozen=True)
class StrategyProposalContentBrief:
    id: UUID
    status: str
    source_creator_profile_baseline_id: UUID
    source_outcome_learning_id: UUID | None
    source_strategy_proposal_id: UUID
    published_content_item_id: UUID | None
    created_at: datetime


class StrategyProposalContentBriefReadRepository(Protocol):
    async def list_for_creator(
        self,
        creator_id: UUID,
        strategy_proposal_id: UUID,
        limit: int,
    ) -> tuple[StrategyProposalContentBrief, ...] | None: ...


@dataclass(frozen=True)
class StrategyProposalOutcomeSnapshot:
    content_brief_id: UUID
    snapshot: ContentBriefOutcomeSnapshot


class StrategyProposalOutcomeSnapshotReadRepository(Protocol):
    async def list_for_creator(
        self, creator_id: UUID, strategy_proposal_id: UUID, limit: int
    ) -> tuple[StrategyProposalOutcomeSnapshot, ...] | None: ...


@dataclass(frozen=True)
class CreatorStrategyProposalSourceProfileBaseline:
    id: UUID
    version: int
    schema_version: str
    created_at: datetime


@dataclass(frozen=True)
class CreatorStrategyProposalDetail:
    strategy_proposal: CreatorStrategyProposal
    source_creator_profile_baseline: CreatorStrategyProposalSourceProfileBaseline
    source_outcome_learning: ContentBriefOutcomeLearning | None


class CreatorStrategyProposalDetailReadRepository(Protocol):
    async def get_for_creator(
        self, creator_id: UUID, strategy_proposal_id: UUID
    ) -> CreatorStrategyProposalDetail | None: ...


class CreatorStrategyProposalUnitOfWork(Protocol):
    @property
    def strategy_proposals(self) -> CreatorStrategyProposalRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...


class CreateCreatorStrategyProposal:
    def __init__(self, unit_of_work: CreatorStrategyProposalUnitOfWork) -> None:
        self._unit_of_work = unit_of_work

    async def execute(
        self, creator_id: UUID, data: CreateCreatorStrategyProposalInput
    ) -> CreatorStrategyProposal:
        if not all(
            value.strip() and len(value) <= 1000
            for value in (data.hypothesis, data.recommended_action)
        ):
            raise CreatorStrategyProposalValidationError
        async with self._unit_of_work:
            proposal = await self._unit_of_work.strategy_proposals.create(creator_id, data)
            if proposal is None:
                raise CreatorStrategyProposalNotFoundError
            await self._unit_of_work.commit()
        return proposal


class ListCreatorStrategyProposals:
    def __init__(self, repository: CreatorStrategyProposalReadRepository) -> None:
        self._repository = repository

    async def execute(
        self, creator_id: UUID, limit: int = 25
    ) -> tuple[CreatorStrategyProposal, ...]:
        if not 1 <= limit <= MAX_STRATEGY_PROPOSALS_PAGE_SIZE:
            raise CreatorStrategyProposalValidationError
        return await self._repository.list_for_creator(creator_id, limit)


class ListStrategyProposalContentBriefs:
    def __init__(self, repository: StrategyProposalContentBriefReadRepository) -> None:
        self._repository = repository

    async def execute(
        self,
        creator_id: UUID,
        strategy_proposal_id: UUID,
        limit: int = 25,
    ) -> tuple[StrategyProposalContentBrief, ...]:
        if not 1 <= limit <= MAX_STRATEGY_PROPOSALS_PAGE_SIZE:
            raise CreatorStrategyProposalValidationError
        briefs = await self._repository.list_for_creator(creator_id, strategy_proposal_id, limit)
        if briefs is None:
            raise CreatorStrategyProposalNotFoundError
        return briefs


class ListStrategyProposalOutcomeSnapshots:
    def __init__(self, repository: StrategyProposalOutcomeSnapshotReadRepository) -> None:
        self._repository = repository

    async def execute(
        self, creator_id: UUID, strategy_proposal_id: UUID, limit: int = 25
    ) -> tuple[StrategyProposalOutcomeSnapshot, ...]:
        if not 1 <= limit <= MAX_STRATEGY_PROPOSALS_PAGE_SIZE:
            raise CreatorStrategyProposalValidationError
        snapshots = await self._repository.list_for_creator(creator_id, strategy_proposal_id, limit)
        if snapshots is None:
            raise CreatorStrategyProposalNotFoundError
        return snapshots


class GetCreatorStrategyProposalDetail:
    def __init__(self, repository: CreatorStrategyProposalDetailReadRepository) -> None:
        self._repository = repository

    async def execute(
        self, creator_id: UUID, strategy_proposal_id: UUID
    ) -> CreatorStrategyProposalDetail:
        detail = await self._repository.get_for_creator(creator_id, strategy_proposal_id)
        if detail is None:
            raise CreatorStrategyProposalNotFoundError
        return detail
