"""Development inspection endpoint for deterministic content metric evidence."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from app.analytics.content_feature_baselines import (
    BuildContentFeatureBaseline,
    ContentFeatureBaseline,
    ContentFeatureBaselineNotFoundError,
    GetLatestContentFeatureBaseline,
    MediaAnalysisSourceChangedError,
    MediaStructureAnalysisError,
)
from app.analytics.creator_feature_performance_patterns import (
    BuildCreatorFeaturePerformancePatterns,
    CreatorFeaturePerformancePatternNotFoundError,
    CreatorFeaturePerformancePatterns,
    FeaturePerformancePattern,
    GetLatestCreatorFeaturePerformancePatterns,
    PatternGroup,
)
from app.analytics.creator_profile_baselines import (
    BuildCreatorProfileBaseline,
    CreatorProfileBaseline,
    CreatorProfileBaselineNotFoundError,
    GetLatestCreatorProfileBaseline,
)
from app.analytics.performance_evidence import (
    ContentPerformanceEvidence,
    ContentPerformanceEvidenceNotFoundError,
    CreatorMetricEvidence,
    CreatorPerformanceEvidence,
)
from app.api.dependencies import (
    get_build_content_feature_baseline as get_build_content_feature_baseline_dependency,
)
from app.api.dependencies import (
    get_build_creator_feature_performance_patterns,
    get_build_creator_profile_baseline,
    get_content_performance_evidence,
    get_creator_performance_evidence,
    get_development_creator_id,
    get_latest_creator_feature_performance_patterns,
    get_latest_creator_profile_baseline,
)
from app.api.dependencies import (
    get_latest_content_feature_baseline as get_latest_content_feature_baseline_dependency,
)

router = APIRouter(prefix="/api/v1/content", tags=["performance-evidence"])
creator_router = APIRouter(prefix="/api/v1/creator", tags=["performance-evidence"])


class MetricEvidenceResponse(BaseModel):
    metric_name: str
    first_value: Decimal
    first_observed_at: datetime
    latest_value: Decimal
    latest_observed_at: datetime
    absolute_change: Decimal
    observation_count: int
    signed_change: Decimal | None = None


class ContentPerformanceEvidenceResponse(BaseModel):
    content_item_id: UUID
    metrics: list[MetricEvidenceResponse]


class CreatorMetricEvidenceResponse(BaseModel):
    metric_name: str
    minimum_value: Decimal
    median_value: Decimal
    maximum_value: Decimal
    earliest_observed_at: datetime
    latest_observed_at: datetime
    contributing_content_count: int
    observation_count: int


class CreatorPerformanceEvidenceResponse(BaseModel):
    metrics: list[CreatorMetricEvidenceResponse]


class CreatorProfileBaselineResponse(BaseModel):
    id: UUID
    version: int
    schema_version: str
    evidence: dict[str, object]
    created_at: datetime


class ContentFeatureBaselineResponse(BaseModel):
    id: UUID
    content_item_id: UUID
    version: int
    schema_version: str
    features: dict[str, object]
    created_at: datetime


class FeaturePerformancePatternGroupResponse(BaseModel):
    label: str
    sample_count: int
    median_performance: Decimal | None


class FeaturePerformancePatternResponse(BaseModel):
    feature_name: str
    feature_schema_versions: list[str]
    metric_name: str
    grouping: str
    feature_median: Decimal | None
    group_a: FeaturePerformancePatternGroupResponse
    group_b: FeaturePerformancePatternGroupResponse
    status: str
    absolute_difference: Decimal | None
    relative_difference: Decimal | None
    direction: str


class CreatorFeaturePerformancePatternsResponse(BaseModel):
    id: UUID
    version: int
    schema_version: str
    analysis_version: str
    patterns: list[FeaturePerformancePatternResponse]
    created_at: datetime


def _baseline_response(baseline: CreatorProfileBaseline) -> CreatorProfileBaselineResponse:
    return CreatorProfileBaselineResponse(
        id=baseline.id,
        version=baseline.version,
        schema_version=baseline.schema_version,
        evidence=baseline.evidence,
        created_at=baseline.created_at,
    )


def _content_feature_baseline_response(
    baseline: ContentFeatureBaseline,
) -> ContentFeatureBaselineResponse:
    return ContentFeatureBaselineResponse(
        id=baseline.id,
        content_item_id=baseline.content_item_id,
        version=baseline.version,
        schema_version=baseline.schema_version,
        features=baseline.features,
        created_at=baseline.created_at,
    )


def _pattern_group_response(group: PatternGroup) -> FeaturePerformancePatternGroupResponse:
    return FeaturePerformancePatternGroupResponse(**group.__dict__)


def _pattern_response(pattern: FeaturePerformancePattern) -> FeaturePerformancePatternResponse:
    return FeaturePerformancePatternResponse(
        feature_name=pattern.feature_name,
        feature_schema_versions=list(pattern.feature_schema_versions),
        metric_name=pattern.metric_name,
        grouping=pattern.grouping,
        feature_median=pattern.feature_median,
        group_a=_pattern_group_response(pattern.group_a),
        group_b=_pattern_group_response(pattern.group_b),
        status=pattern.status,
        absolute_difference=pattern.absolute_difference,
        relative_difference=pattern.relative_difference,
        direction=pattern.direction,
    )


def _patterns_response(
    artifact: CreatorFeaturePerformancePatterns,
) -> CreatorFeaturePerformancePatternsResponse:
    return CreatorFeaturePerformancePatternsResponse(
        id=artifact.id,
        version=artifact.version,
        schema_version=artifact.schema_version,
        analysis_version=artifact.analysis_version,
        patterns=[_pattern_response(item) for item in artifact.patterns],
        created_at=artifact.created_at,
    )


@router.get(
    "/{content_item_id}/performance-evidence",
    response_model=ContentPerformanceEvidenceResponse,
)
async def get_performance_evidence(
    content_item_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[ContentPerformanceEvidence, Depends(get_content_performance_evidence)],
) -> ContentPerformanceEvidenceResponse:
    try:
        evidence = await service.execute(creator_id, content_item_id)
    except ContentPerformanceEvidenceNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Content item not found"
        ) from error
    return ContentPerformanceEvidenceResponse(
        content_item_id=content_item_id,
        metrics=[MetricEvidenceResponse(**item.__dict__) for item in evidence],
    )


@router.get(
    "/{content_item_id}/feature-baseline",
    response_model=ContentFeatureBaselineResponse,
)
async def get_latest_content_feature_baseline(
    content_item_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        GetLatestContentFeatureBaseline,
        Depends(get_latest_content_feature_baseline_dependency),
    ],
) -> ContentFeatureBaselineResponse:
    baseline = await service.execute(creator_id, content_item_id)
    if baseline is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Content item not found")
    return _content_feature_baseline_response(baseline)


@router.post(
    "/{content_item_id}/feature-baseline",
    response_model=ContentFeatureBaselineResponse,
    status_code=status.HTTP_201_CREATED,
)
async def build_content_feature_baseline(
    content_item_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        BuildContentFeatureBaseline,
        Depends(get_build_content_feature_baseline_dependency),
    ],
) -> ContentFeatureBaselineResponse:
    try:
        baseline = await service.execute(creator_id, content_item_id)
    except ContentFeatureBaselineNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Content item not found"
        ) from error
    except MediaStructureAnalysisError as error:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Media analysis failed",
        ) from error
    except MediaAnalysisSourceChangedError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Media changed during analysis; retry the request",
        ) from error
    return _content_feature_baseline_response(baseline)


@creator_router.get("/performance-evidence", response_model=CreatorPerformanceEvidenceResponse)
async def get_creator_evidence(
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[CreatorPerformanceEvidence, Depends(get_creator_performance_evidence)],
) -> CreatorPerformanceEvidenceResponse:
    evidence: tuple[CreatorMetricEvidence, ...] = await service.execute(creator_id)
    return CreatorPerformanceEvidenceResponse(
        metrics=[CreatorMetricEvidenceResponse(**item.__dict__) for item in evidence]
    )


@creator_router.get("/profile-baseline", response_model=CreatorProfileBaselineResponse)
async def get_latest_profile_baseline(
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        GetLatestCreatorProfileBaseline,
        Depends(get_latest_creator_profile_baseline),
    ],
) -> CreatorProfileBaselineResponse:
    baseline = await service.execute(creator_id)
    if baseline is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Creator profile baseline not found",
        )
    return _baseline_response(baseline)


@creator_router.post(
    "/profile-baseline",
    response_model=CreatorProfileBaselineResponse,
    status_code=status.HTTP_201_CREATED,
)
async def build_profile_baseline(
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[BuildCreatorProfileBaseline, Depends(get_build_creator_profile_baseline)],
) -> CreatorProfileBaselineResponse:
    try:
        baseline = await service.execute(creator_id)
    except CreatorProfileBaselineNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Creator profile baseline not found",
        ) from error
    return _baseline_response(baseline)


@creator_router.post(
    "/feature-performance-patterns",
    response_model=CreatorFeaturePerformancePatternsResponse,
    status_code=status.HTTP_201_CREATED,
)
async def build_feature_performance_patterns(
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        BuildCreatorFeaturePerformancePatterns,
        Depends(get_build_creator_feature_performance_patterns),
    ],
) -> CreatorFeaturePerformancePatternsResponse:
    try:
        artifact = await service.execute(creator_id)
    except CreatorFeaturePerformancePatternNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Creator not found"
        ) from error
    return _patterns_response(artifact)


@creator_router.get(
    "/feature-performance-patterns/latest",
    response_model=CreatorFeaturePerformancePatternsResponse,
)
async def get_latest_feature_performance_patterns(
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        GetLatestCreatorFeaturePerformancePatterns,
        Depends(get_latest_creator_feature_performance_patterns),
    ],
) -> CreatorFeaturePerformancePatternsResponse:
    try:
        artifact = await service.execute(creator_id)
    except CreatorFeaturePerformancePatternNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Creator feature/performance patterns not found",
        ) from error
    return _patterns_response(artifact)
