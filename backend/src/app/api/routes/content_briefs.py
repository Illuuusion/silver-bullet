"""Development creator-scoped inspection routes for draft content briefs."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.analytics.performance_evidence import MetricEvidence
from app.api.dependencies import (
    get_capture_content_brief_outcome_snapshot,
    get_create_content_brief,
    get_create_content_brief_outcome_learning,
    get_development_creator_id,
    get_list_content_brief_outcome_learnings,
    get_list_content_briefs,
    get_mark_content_brief_published,
    get_mark_content_brief_ready,
)
from app.api.dependencies import (
    get_content_brief_outcome_evidence as get_content_brief_outcome_evidence_dependency,
)
from app.api.dependencies import (
    get_content_brief_outcome_intelligence_context as get_outcome_intelligence_context_dependency,
)
from app.api.dependencies import (
    get_content_brief_planning_context as get_content_brief_planning_context_dependency,
)
from app.api.dependencies import (
    get_latest_content_brief_outcome_snapshot as get_latest_snapshot_dependency,
)
from app.planning.content_brief_outcome_evidence import (
    ContentBriefOutcomeNotFoundError,
    ContentBriefOutcomeUnavailableError,
    GetContentBriefOutcomeEvidence,
)
from app.planning.content_brief_outcome_intelligence_context import (
    ContentBriefOutcomeIntelligenceContext,
    GetContentBriefOutcomeIntelligenceContext,
)
from app.planning.content_brief_outcome_learnings import (
    MAX_OUTCOME_LEARNINGS_PAGE_SIZE,
    ContentBriefOutcomeLearning,
    ContentBriefOutcomeLearningNotFoundError,
    ContentBriefOutcomeLearningValidationError,
    CreateContentBriefOutcomeLearning,
    CreateContentBriefOutcomeLearningInput,
    ListContentBriefOutcomeLearnings,
)
from app.planning.content_brief_outcome_snapshots import (
    CaptureContentBriefOutcomeSnapshot,
    ContentBriefOutcomeSnapshot,
    ContentBriefOutcomeSnapshotNotFoundError,
    ContentBriefOutcomeSnapshotUnavailableError,
    GetLatestContentBriefOutcomeSnapshot,
)
from app.planning.content_brief_planning_context import (
    ContentBriefPlanningContext,
    GetContentBriefPlanningContext,
)
from app.planning.content_briefs import (
    DEFAULT_CONTENT_BRIEFS_PAGE_SIZE,
    MAX_CONTENT_BRIEFS_PAGE_SIZE,
    ContentBrief,
    ContentBriefLineageMismatchError,
    ContentBriefNotFoundError,
    ContentBriefPublicationConflictError,
    ContentBriefSourceBaselineNotFoundError,
    ContentBriefValidationError,
    CreateContentBrief,
    CreateContentBriefInput,
    ListContentBriefs,
    MarkContentBriefPublished,
    MarkContentBriefReady,
)

router = APIRouter(prefix="/api/v1/creator/content-briefs", tags=["content-briefs"])


class ContentBriefCreateRequest(BaseModel):
    source_creator_profile_baseline_id: UUID
    source_outcome_learning_id: UUID | None = None
    source_strategy_proposal_id: UUID | None = None
    objective: str = Field(min_length=1, max_length=500)
    concept: str = Field(min_length=1, max_length=2000)
    hook: str = Field(min_length=1, max_length=500)
    intended_content_format: str = Field(min_length=1, max_length=128)


class ContentBriefResponse(BaseModel):
    id: UUID
    source_creator_profile_baseline_id: UUID | None
    source_outcome_learning_id: UUID | None
    source_strategy_proposal_id: UUID | None
    status: str
    objective: str
    concept: str
    hook: str
    intended_content_format: str
    published_content_item_id: UUID | None
    created_at: datetime


class ContentBriefPublishRequest(BaseModel):
    content_item_id: UUID


class ContentBriefMetricEvidenceResponse(BaseModel):
    metric_name: str
    first_value: Decimal
    first_observed_at: datetime
    latest_value: Decimal
    latest_observed_at: datetime
    absolute_change: Decimal
    observation_count: int


class ContentBriefOutcomeEvidenceResponse(BaseModel):
    content_brief_id: UUID
    published_content_item_id: UUID
    metrics: list[ContentBriefMetricEvidenceResponse]


class ContentBriefTranscriptEvidenceSummaryResponse(BaseModel):
    included_transcript_count: int
    character_count_total: int
    non_whitespace_character_count_total: int
    line_count_total: int
    whitespace_delimited_token_count_total: int


class ContentBriefVisualObservationEvidenceSummaryResponse(BaseModel):
    included_observation_count: int
    contributing_media_asset_count: int
    observation_kind_counts: dict[str, int]


class ContentBriefFeatureFactsResponse(BaseModel):
    schema_version: str
    caption_present: bool
    caption_length: int
    hashtag_count: int
    mention_count: int
    duration_seconds: str | None
    published_at_present: bool
    transcript_present: bool = False
    transcript_count: int = 0
    transcript_character_count_total: int = 0
    transcript_non_whitespace_character_count_total: int = 0
    transcript_line_count_total: int = 0
    transcript_whitespace_delimited_token_count_total: int = 0
    visual_evidence_present: bool = False
    visual_observation_count: int = 0
    visual_contributing_media_asset_count: int = 0
    visual_observation_kind_count: int = 0


class ContentBriefFeatureBaselineContextResponse(BaseModel):
    id: UUID
    version: int
    schema_version: str
    features: ContentBriefFeatureFactsResponse
    created_at: datetime


class ContentBriefOutcomeIntelligenceContextResponse(BaseModel):
    content_brief_id: UUID
    published_content_item_id: UUID
    metrics: list[ContentBriefMetricEvidenceResponse]
    latest_feature_baseline: ContentBriefFeatureBaselineContextResponse | None
    transcript_evidence: ContentBriefTranscriptEvidenceSummaryResponse
    visual_observation_evidence: ContentBriefVisualObservationEvidenceSummaryResponse


class ContentBriefOutcomeSnapshotIntelligenceContextResponse(BaseModel):
    published_content_item_id: UUID
    latest_feature_baseline: ContentBriefFeatureBaselineContextResponse | None
    transcript_evidence: ContentBriefTranscriptEvidenceSummaryResponse
    visual_observation_evidence: ContentBriefVisualObservationEvidenceSummaryResponse


class ContentBriefOutcomeSnapshotResponse(BaseModel):
    id: UUID
    version: int
    schema_version: str
    created_at: datetime
    content_brief_id: UUID
    published_content_item_id: UUID
    metrics: list[ContentBriefMetricEvidenceResponse]
    content_intelligence_context: ContentBriefOutcomeSnapshotIntelligenceContextResponse | None


class ContentBriefOutcomeLearningCreateRequest(BaseModel):
    outcome_snapshot_id: UUID
    what_worked: str = Field(min_length=1, max_length=1000)
    what_to_change: str = Field(min_length=1, max_length=1000)


class ContentBriefOutcomeLearningResponse(BaseModel):
    id: UUID
    content_brief_id: UUID
    outcome_snapshot_id: UUID
    what_worked: str
    what_to_change: str
    created_at: datetime


class ContentBriefSourceProfileBaselineResponse(BaseModel):
    id: UUID
    version: int
    schema_version: str
    created_at: datetime


class ContentBriefSourceStrategyProposalResponse(BaseModel):
    id: UUID
    source_creator_profile_baseline_id: UUID
    source_outcome_learning_id: UUID | None
    hypothesis: str
    recommended_action: str
    created_at: datetime


class ContentBriefPlanningContextResponse(BaseModel):
    content_brief: ContentBriefResponse
    source_creator_profile_baseline: ContentBriefSourceProfileBaselineResponse
    source_outcome_learning: ContentBriefOutcomeLearningResponse | None
    source_strategy_proposal: ContentBriefSourceStrategyProposalResponse | None


def _response(brief: ContentBrief) -> ContentBriefResponse:
    return ContentBriefResponse(
        id=brief.id,
        source_creator_profile_baseline_id=brief.source_creator_profile_baseline_id,
        source_outcome_learning_id=brief.source_outcome_learning_id,
        source_strategy_proposal_id=brief.source_strategy_proposal_id,
        status=brief.status,
        objective=brief.objective,
        concept=brief.concept,
        hook=brief.hook,
        intended_content_format=brief.intended_content_format,
        published_content_item_id=brief.published_content_item_id,
        created_at=brief.created_at,
    )


def _metric_response(metric: MetricEvidence) -> ContentBriefMetricEvidenceResponse:
    return ContentBriefMetricEvidenceResponse(**metric.__dict__)


def _outcome_intelligence_context_response(
    outcome: ContentBriefOutcomeIntelligenceContext,
) -> ContentBriefOutcomeIntelligenceContextResponse:
    context = outcome.context
    return ContentBriefOutcomeIntelligenceContextResponse(
        content_brief_id=outcome.content_brief_id,
        published_content_item_id=outcome.published_content_item_id,
        metrics=[_metric_response(metric) for metric in context.metrics],
        latest_feature_baseline=(
            None
            if context.latest_feature_baseline is None
            else ContentBriefFeatureBaselineContextResponse(
                id=context.latest_feature_baseline.id,
                version=context.latest_feature_baseline.version,
                schema_version=context.latest_feature_baseline.schema_version,
                features=ContentBriefFeatureFactsResponse.model_validate(
                    context.latest_feature_baseline.features
                ),
                created_at=context.latest_feature_baseline.created_at,
            )
        ),
        transcript_evidence=ContentBriefTranscriptEvidenceSummaryResponse(
            **context.transcript_evidence.__dict__
        ),
        visual_observation_evidence=ContentBriefVisualObservationEvidenceSummaryResponse(
            **context.visual_observation_evidence.__dict__
        ),
    )


def _snapshot_response(
    snapshot: ContentBriefOutcomeSnapshot,
) -> ContentBriefOutcomeSnapshotResponse:
    return ContentBriefOutcomeSnapshotResponse(
        id=snapshot.id,
        version=snapshot.version,
        schema_version=snapshot.schema_version,
        created_at=snapshot.created_at,
        content_brief_id=snapshot.content_brief_id,
        published_content_item_id=snapshot.published_content_item_id,
        metrics=[_metric_response(metric) for metric in snapshot.metrics],
        content_intelligence_context=(
            None
            if snapshot.content_intelligence_context is None
            else ContentBriefOutcomeSnapshotIntelligenceContextResponse(
                published_content_item_id=(snapshot.content_intelligence_context.content_item_id),
                latest_feature_baseline=(
                    None
                    if snapshot.content_intelligence_context.latest_feature_baseline is None
                    else ContentBriefFeatureBaselineContextResponse(
                        id=snapshot.content_intelligence_context.latest_feature_baseline.id,
                        version=snapshot.content_intelligence_context.latest_feature_baseline.version,
                        schema_version=(
                            snapshot.content_intelligence_context.latest_feature_baseline.schema_version
                        ),
                        features=ContentBriefFeatureFactsResponse.model_validate(
                            snapshot.content_intelligence_context.latest_feature_baseline.features
                        ),
                        created_at=(
                            snapshot.content_intelligence_context.latest_feature_baseline.created_at
                        ),
                    )
                ),
                transcript_evidence=ContentBriefTranscriptEvidenceSummaryResponse(
                    **snapshot.content_intelligence_context.transcript_evidence.__dict__
                ),
                visual_observation_evidence=ContentBriefVisualObservationEvidenceSummaryResponse(
                    **snapshot.content_intelligence_context.visual_observation_evidence.__dict__
                ),
            )
        ),
    )


def _learning_response(
    learning: ContentBriefOutcomeLearning,
) -> ContentBriefOutcomeLearningResponse:
    return ContentBriefOutcomeLearningResponse(
        id=learning.id,
        content_brief_id=learning.content_brief_id,
        outcome_snapshot_id=learning.outcome_snapshot_id,
        what_worked=learning.what_worked,
        what_to_change=learning.what_to_change,
        created_at=learning.created_at,
    )


def _planning_context_response(
    context: ContentBriefPlanningContext,
) -> ContentBriefPlanningContextResponse:
    baseline = context.source_creator_profile_baseline
    return ContentBriefPlanningContextResponse(
        content_brief=_response(context.content_brief),
        source_creator_profile_baseline=ContentBriefSourceProfileBaselineResponse(
            id=baseline.id,
            version=baseline.version,
            schema_version=baseline.schema_version,
            created_at=baseline.created_at,
        ),
        source_outcome_learning=(
            None
            if context.source_outcome_learning is None
            else _learning_response(context.source_outcome_learning)
        ),
        source_strategy_proposal=(
            None
            if context.source_strategy_proposal is None
            else ContentBriefSourceStrategyProposalResponse(
                id=context.source_strategy_proposal.id,
                source_creator_profile_baseline_id=(
                    context.source_strategy_proposal.source_creator_profile_baseline_id
                ),
                source_outcome_learning_id=(
                    context.source_strategy_proposal.source_outcome_learning_id
                ),
                hypothesis=context.source_strategy_proposal.hypothesis,
                recommended_action=context.source_strategy_proposal.recommended_action,
                created_at=context.source_strategy_proposal.created_at,
            )
        ),
    )


@router.post("", response_model=ContentBriefResponse, status_code=status.HTTP_201_CREATED)
async def create_content_brief(
    request: ContentBriefCreateRequest,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[CreateContentBrief, Depends(get_create_content_brief)],
) -> ContentBriefResponse:
    try:
        brief = await service.execute(
            creator_id,
            CreateContentBriefInput(
                source_creator_profile_baseline_id=request.source_creator_profile_baseline_id,
                source_outcome_learning_id=request.source_outcome_learning_id,
                source_strategy_proposal_id=request.source_strategy_proposal_id,
                objective=request.objective,
                concept=request.concept,
                hook=request.hook,
                intended_content_format=request.intended_content_format,
            ),
        )
    except ContentBriefSourceBaselineNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Creator profile baseline not found",
        ) from error
    except ContentBriefValidationError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid content brief",
        ) from error
    except ContentBriefLineageMismatchError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Content brief lineage does not match strategy proposal",
        ) from error
    return _response(brief)


@router.post("/{content_brief_id}/ready", response_model=ContentBriefResponse)
async def mark_content_brief_ready(
    content_brief_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[MarkContentBriefReady, Depends(get_mark_content_brief_ready)],
) -> ContentBriefResponse:
    try:
        brief = await service.execute(creator_id, content_brief_id)
    except ContentBriefNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Content brief not found",
        ) from error
    return _response(brief)


@router.post("/{content_brief_id}/published", response_model=ContentBriefResponse)
async def mark_content_brief_published(
    content_brief_id: UUID,
    request: ContentBriefPublishRequest,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[MarkContentBriefPublished, Depends(get_mark_content_brief_published)],
) -> ContentBriefResponse:
    try:
        brief = await service.execute(creator_id, content_brief_id, request.content_item_id)
    except ContentBriefNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Content brief or content item not found",
        ) from error
    except ContentBriefPublicationConflictError as error:
        detail = (
            "Content brief is not ready"
            if str(error) == "not_ready"
            else "Content brief is already published to a different content item"
        )
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail) from error
    return _response(brief)


@router.get(
    "/{content_brief_id}/planning-context",
    response_model=ContentBriefPlanningContextResponse,
)
async def get_content_brief_planning_context(
    content_brief_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        GetContentBriefPlanningContext,
        Depends(get_content_brief_planning_context_dependency),
    ],
) -> ContentBriefPlanningContextResponse:
    try:
        return _planning_context_response(await service.execute(creator_id, content_brief_id))
    except ContentBriefNotFoundError as error:
        raise HTTPException(
            status_code=404,
            detail="Content brief planning context not found",
        ) from error


@router.get(
    "/{content_brief_id}/outcome-evidence",
    response_model=ContentBriefOutcomeEvidenceResponse,
)
async def get_content_brief_outcome_evidence(
    content_brief_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        GetContentBriefOutcomeEvidence,
        Depends(get_content_brief_outcome_evidence_dependency),
    ],
) -> ContentBriefOutcomeEvidenceResponse:
    try:
        outcome = await service.execute(creator_id, content_brief_id)
    except ContentBriefOutcomeNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Content brief not found",
        ) from error
    except ContentBriefOutcomeUnavailableError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Content brief has no published outcome",
        ) from error
    return ContentBriefOutcomeEvidenceResponse(
        content_brief_id=outcome.content_brief_id,
        published_content_item_id=outcome.published_content_item_id,
        metrics=[_metric_response(metric) for metric in outcome.metrics],
    )


@router.get(
    "/{content_brief_id}/outcome-intelligence-context",
    response_model=ContentBriefOutcomeIntelligenceContextResponse,
)
async def get_content_brief_outcome_intelligence_context(
    content_brief_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        GetContentBriefOutcomeIntelligenceContext,
        Depends(get_outcome_intelligence_context_dependency),
    ],
) -> ContentBriefOutcomeIntelligenceContextResponse:
    try:
        return _outcome_intelligence_context_response(
            await service.execute(creator_id, content_brief_id)
        )
    except ContentBriefOutcomeNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Content brief not found",
        ) from error
    except ContentBriefOutcomeUnavailableError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Content brief has no published outcome",
        ) from error


@router.post(
    "/{content_brief_id}/outcome-snapshots",
    response_model=ContentBriefOutcomeSnapshotResponse,
    status_code=status.HTTP_201_CREATED,
)
async def capture_content_brief_outcome_snapshot(
    content_brief_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        CaptureContentBriefOutcomeSnapshot,
        Depends(get_capture_content_brief_outcome_snapshot),
    ],
) -> ContentBriefOutcomeSnapshotResponse:
    try:
        return _snapshot_response(await service.execute(creator_id, content_brief_id))
    except ContentBriefOutcomeSnapshotNotFoundError as error:
        raise HTTPException(status_code=404, detail="Content brief not found") from error
    except ContentBriefOutcomeSnapshotUnavailableError as error:
        raise HTTPException(
            status_code=409, detail="Content brief has no published outcome"
        ) from error


@router.get(
    "/{content_brief_id}/outcome-snapshots/latest",
    response_model=ContentBriefOutcomeSnapshotResponse,
)
async def get_latest_content_brief_outcome_snapshot(
    content_brief_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        GetLatestContentBriefOutcomeSnapshot,
        Depends(get_latest_snapshot_dependency),
    ],
) -> ContentBriefOutcomeSnapshotResponse:
    snapshot = await service.execute(creator_id, content_brief_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Content brief outcome snapshot not found")
    return _snapshot_response(snapshot)


@router.post(
    "/{content_brief_id}/outcome-learnings",
    response_model=ContentBriefOutcomeLearningResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_content_brief_outcome_learning(
    content_brief_id: UUID,
    request: ContentBriefOutcomeLearningCreateRequest,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        CreateContentBriefOutcomeLearning,
        Depends(get_create_content_brief_outcome_learning),
    ],
) -> ContentBriefOutcomeLearningResponse:
    try:
        learning = await service.execute(
            creator_id,
            content_brief_id,
            CreateContentBriefOutcomeLearningInput(
                outcome_snapshot_id=request.outcome_snapshot_id,
                what_worked=request.what_worked,
                what_to_change=request.what_to_change,
            ),
        )
    except ContentBriefOutcomeLearningNotFoundError as error:
        raise HTTPException(
            status_code=404,
            detail="Content brief outcome snapshot not found",
        ) from error
    except ContentBriefOutcomeLearningValidationError as error:
        raise HTTPException(
            status_code=422,
            detail="Invalid content brief outcome learning",
        ) from error
    return _learning_response(learning)


@router.get(
    "/{content_brief_id}/outcome-learnings",
    response_model=list[ContentBriefOutcomeLearningResponse],
)
async def list_content_brief_outcome_learnings(
    content_brief_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        ListContentBriefOutcomeLearnings,
        Depends(get_list_content_brief_outcome_learnings),
    ],
    limit: Annotated[int, Query(ge=1, le=MAX_OUTCOME_LEARNINGS_PAGE_SIZE)] = 25,
) -> list[ContentBriefOutcomeLearningResponse]:
    try:
        learnings = await service.execute(creator_id, content_brief_id, limit)
    except ContentBriefOutcomeLearningNotFoundError as error:
        raise HTTPException(status_code=404, detail="Content brief not found") from error
    except ContentBriefOutcomeLearningValidationError as error:
        raise HTTPException(status_code=422, detail="Invalid outcome learning limit") from error
    return [_learning_response(learning) for learning in learnings]


@router.get("", response_model=list[ContentBriefResponse])
async def list_content_briefs(
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[ListContentBriefs, Depends(get_list_content_briefs)],
    limit: Annotated[
        int,
        Query(ge=1, le=MAX_CONTENT_BRIEFS_PAGE_SIZE),
    ] = DEFAULT_CONTENT_BRIEFS_PAGE_SIZE,
) -> list[ContentBriefResponse]:
    return [_response(brief) for brief in await service.execute(creator_id, limit)]
