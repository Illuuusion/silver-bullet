import logging
from datetime import datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.api.dependencies import (
    get_create_creator_strategy_proposal,
    get_creator_strategy_proposal_detail,
    get_development_creator_id,
    get_generate_strategy_draft,
    get_list_creator_strategy_proposals,
    get_list_strategy_proposal_content_briefs,
    get_list_strategy_proposal_outcome_snapshots,
)
from app.api.dependencies import (
    get_latest_strategy_draft as get_latest_strategy_draft_service,
)
from app.planning.content_brief_outcome_learnings import ContentBriefOutcomeLearning
from app.planning.strategy_drafts import (
    GenerateStrategyDraft,
    GetLatestStrategyDraft,
    StrategyDraft,
    StrategyDraftInputUnavailableError,
    StrategyDraftInvalidEvidenceReferenceError,
    StrategyDraftInvalidSuccessMetricError,
    StrategyDraftNotFoundError,
    StrategyDraftOutput,
    StrategyDraftPolicyViolationError,
    StrategyDraftProviderError,
)
from app.planning.strategy_proposals import (
    MAX_STRATEGY_PROPOSALS_PAGE_SIZE,
    CreateCreatorStrategyProposal,
    CreateCreatorStrategyProposalInput,
    CreatorStrategyProposal,
    CreatorStrategyProposalDetail,
    CreatorStrategyProposalNotFoundError,
    CreatorStrategyProposalValidationError,
    GetCreatorStrategyProposalDetail,
    ListCreatorStrategyProposals,
    ListStrategyProposalContentBriefs,
    ListStrategyProposalOutcomeSnapshots,
    StrategyProposalContentBrief,
    StrategyProposalEvidence,
    StrategyProposalOutcomeSnapshot,
)

router = APIRouter(prefix="/api/v1/creator/strategy-proposals", tags=["strategy-proposals"])
logger = logging.getLogger(__name__)


class CreateStrategyProposalRequest(BaseModel):
    source_creator_profile_baseline_id: UUID
    source_outcome_learning_id: UUID | None = None
    hypothesis: str = Field(max_length=1000)
    recommended_action: str = Field(max_length=1000)


class StrategyProposalResponse(BaseModel):
    id: UUID
    source_creator_profile_baseline_id: UUID
    source_outcome_learning_id: UUID | None
    hypothesis: str
    recommended_action: str
    evidence: StrategyProposalEvidence | None
    created_at: datetime


class StrategyProposalSourceProfileBaselineResponse(BaseModel):
    id: UUID
    version: int
    schema_version: str
    created_at: datetime


class StrategyProposalSourceOutcomeLearningResponse(BaseModel):
    id: UUID
    content_brief_id: UUID
    outcome_snapshot_id: UUID
    what_worked: str
    what_to_change: str
    created_at: datetime


class StrategyProposalDetailResponse(BaseModel):
    strategy_proposal: StrategyProposalResponse
    source_creator_profile_baseline: StrategyProposalSourceProfileBaselineResponse
    source_outcome_learning: StrategyProposalSourceOutcomeLearningResponse | None


class StrategyProposalContentBriefResponse(BaseModel):
    id: UUID
    status: str
    source_creator_profile_baseline_id: UUID
    source_outcome_learning_id: UUID | None
    source_strategy_proposal_id: UUID
    published_content_item_id: UUID | None
    created_at: datetime


class StrategyProposalMetricEvidenceResponse(BaseModel):
    metric_name: str
    first_value: Decimal
    first_observed_at: datetime
    latest_value: Decimal
    latest_observed_at: datetime
    absolute_change: Decimal
    observation_count: int


class StrategyProposalOutcomeSnapshotResponse(BaseModel):
    content_brief_id: UUID
    published_content_item_id: UUID
    id: UUID
    version: int
    schema_version: str
    created_at: datetime
    metrics: list[StrategyProposalMetricEvidenceResponse]


class StrategyDraftResponse(BaseModel):
    id: UUID
    strategy_proposal_id: UUID
    version: int
    model_provider: str
    model_name: str
    prompt_version: str
    output_schema_version: str
    output: StrategyDraftOutput
    created_at: datetime


@router.post("", response_model=StrategyProposalResponse, status_code=status.HTTP_201_CREATED)
async def create_strategy_proposal(
    request: CreateStrategyProposalRequest,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        CreateCreatorStrategyProposal,
        Depends(get_create_creator_strategy_proposal),
    ],
) -> StrategyProposalResponse:
    try:
        data = CreateCreatorStrategyProposalInput(**request.model_dump())
        return _response(await service.execute(creator_id, data))
    except CreatorStrategyProposalNotFoundError as error:
        raise HTTPException(status_code=404, detail="Strategy proposal source not found") from error
    except CreatorStrategyProposalValidationError as error:
        raise HTTPException(status_code=422, detail="Invalid strategy proposal") from error


@router.get("", response_model=list[StrategyProposalResponse])
async def list_strategy_proposals(
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[ListCreatorStrategyProposals, Depends(get_list_creator_strategy_proposals)],
    limit: Annotated[int, Query(ge=1, le=MAX_STRATEGY_PROPOSALS_PAGE_SIZE)] = 25,
) -> list[StrategyProposalResponse]:
    return [_response(item) for item in await service.execute(creator_id, limit)]


@router.post(
    "/{strategy_proposal_id}/drafts",
    response_model=StrategyDraftResponse,
    status_code=status.HTTP_201_CREATED,
)
async def generate_strategy_draft(
    strategy_proposal_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[GenerateStrategyDraft, Depends(get_generate_strategy_draft)],
) -> StrategyDraftResponse:
    try:
        return _draft_response(await service.execute(creator_id, strategy_proposal_id))
    except StrategyDraftNotFoundError as error:
        raise HTTPException(status_code=404, detail="Strategy proposal not found") from error
    except StrategyDraftInputUnavailableError as error:
        raise HTTPException(
            status_code=409, detail="Strategy proposal evidence is unavailable"
        ) from error
    except StrategyDraftInvalidEvidenceReferenceError as error:
        raise HTTPException(
            status_code=502, detail="Strategy draft generation returned invalid evidence"
        ) from error
    except StrategyDraftInvalidSuccessMetricError as error:
        raise HTTPException(
            status_code=502, detail="Strategy draft generation returned invalid success metrics"
        ) from error
    except StrategyDraftPolicyViolationError as error:
        logger.warning(
            "strategy_draft_policy_violation rule=%s direction_index=%s field=%s",
            error.rule_code,
            error.direction_index,
            error.field_name,
        )
        raise HTTPException(
            status_code=502,
            detail="Strategy draft generation violated evidence-discipline rules",
        ) from error
    except StrategyDraftProviderError as error:
        raise HTTPException(
            status_code=503, detail="Strategy draft provider is unavailable"
        ) from error


@router.get("/{strategy_proposal_id}/drafts/latest", response_model=StrategyDraftResponse)
async def get_latest_strategy_draft(
    strategy_proposal_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[GetLatestStrategyDraft, Depends(get_latest_strategy_draft_service)],
) -> StrategyDraftResponse:
    try:
        return _draft_response(await service.execute(creator_id, strategy_proposal_id))
    except StrategyDraftNotFoundError as error:
        raise HTTPException(status_code=404, detail="Strategy draft not found") from error


@router.get(
    "/{strategy_proposal_id}/content-briefs",
    response_model=list[StrategyProposalContentBriefResponse],
)
async def list_strategy_proposal_content_briefs(
    strategy_proposal_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        ListStrategyProposalContentBriefs,
        Depends(get_list_strategy_proposal_content_briefs),
    ],
    limit: Annotated[int, Query(ge=1, le=MAX_STRATEGY_PROPOSALS_PAGE_SIZE)] = 25,
) -> list[StrategyProposalContentBriefResponse]:
    try:
        return [
            _content_brief_response(item)
            for item in await service.execute(creator_id, strategy_proposal_id, limit)
        ]
    except CreatorStrategyProposalNotFoundError as error:
        raise HTTPException(status_code=404, detail="Strategy proposal not found") from error


@router.get(
    "/{strategy_proposal_id}/outcome-snapshots",
    response_model=list[StrategyProposalOutcomeSnapshotResponse],
)
async def list_strategy_proposal_outcome_snapshots(
    strategy_proposal_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        ListStrategyProposalOutcomeSnapshots,
        Depends(get_list_strategy_proposal_outcome_snapshots),
    ],
    limit: Annotated[int, Query(ge=1, le=MAX_STRATEGY_PROPOSALS_PAGE_SIZE)] = 25,
) -> list[StrategyProposalOutcomeSnapshotResponse]:
    try:
        return [
            _outcome_snapshot_response(item)
            for item in await service.execute(creator_id, strategy_proposal_id, limit)
        ]
    except CreatorStrategyProposalNotFoundError as error:
        raise HTTPException(status_code=404, detail="Strategy proposal not found") from error


@router.get("/{strategy_proposal_id}", response_model=StrategyProposalDetailResponse)
async def get_strategy_proposal_detail(
    strategy_proposal_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        GetCreatorStrategyProposalDetail, Depends(get_creator_strategy_proposal_detail)
    ],
) -> StrategyProposalDetailResponse:
    try:
        return _detail_response(await service.execute(creator_id, strategy_proposal_id))
    except CreatorStrategyProposalNotFoundError as error:
        raise HTTPException(status_code=404, detail="Strategy proposal not found") from error


def _response(proposal: CreatorStrategyProposal) -> StrategyProposalResponse:
    return StrategyProposalResponse(
        id=proposal.id,
        source_creator_profile_baseline_id=proposal.source_creator_profile_baseline_id,
        source_outcome_learning_id=proposal.source_outcome_learning_id,
        hypothesis=proposal.hypothesis,
        recommended_action=proposal.recommended_action,
        evidence=proposal.evidence,
        created_at=proposal.created_at,
    )


def _draft_response(draft: StrategyDraft) -> StrategyDraftResponse:
    return StrategyDraftResponse(
        id=draft.id,
        strategy_proposal_id=draft.strategy_proposal_id,
        version=draft.version,
        model_provider=draft.model_provider,
        model_name=draft.model_name,
        prompt_version=draft.prompt_version,
        output_schema_version=draft.output_schema_version,
        output=draft.output,
        created_at=draft.created_at,
    )


def _detail_response(detail: CreatorStrategyProposalDetail) -> StrategyProposalDetailResponse:
    baseline = detail.source_creator_profile_baseline
    return StrategyProposalDetailResponse(
        strategy_proposal=_response(detail.strategy_proposal),
        source_creator_profile_baseline=StrategyProposalSourceProfileBaselineResponse(
            id=baseline.id,
            version=baseline.version,
            schema_version=baseline.schema_version,
            created_at=baseline.created_at,
        ),
        source_outcome_learning=(
            None
            if detail.source_outcome_learning is None
            else _learning_response(detail.source_outcome_learning)
        ),
    )


def _learning_response(
    learning: ContentBriefOutcomeLearning,
) -> StrategyProposalSourceOutcomeLearningResponse:
    return StrategyProposalSourceOutcomeLearningResponse(
        id=learning.id,
        content_brief_id=learning.content_brief_id,
        outcome_snapshot_id=learning.outcome_snapshot_id,
        what_worked=learning.what_worked,
        what_to_change=learning.what_to_change,
        created_at=learning.created_at,
    )


def _content_brief_response(
    brief: StrategyProposalContentBrief,
) -> StrategyProposalContentBriefResponse:
    return StrategyProposalContentBriefResponse(
        id=brief.id,
        status=brief.status,
        source_creator_profile_baseline_id=brief.source_creator_profile_baseline_id,
        source_outcome_learning_id=brief.source_outcome_learning_id,
        source_strategy_proposal_id=brief.source_strategy_proposal_id,
        published_content_item_id=brief.published_content_item_id,
        created_at=brief.created_at,
    )


def _outcome_snapshot_response(
    outcome: StrategyProposalOutcomeSnapshot,
) -> StrategyProposalOutcomeSnapshotResponse:
    snapshot = outcome.snapshot
    return StrategyProposalOutcomeSnapshotResponse(
        content_brief_id=outcome.content_brief_id,
        published_content_item_id=snapshot.published_content_item_id,
        id=snapshot.id,
        version=snapshot.version,
        schema_version=snapshot.schema_version,
        created_at=snapshot.created_at,
        metrics=[
            StrategyProposalMetricEvidenceResponse(**metric.__dict__) for metric in snapshot.metrics
        ],
    )
