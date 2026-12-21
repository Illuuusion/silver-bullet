"""Read-only deterministic content intelligence context for strategist review."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from app.analytics.content_feature_baselines import ContentFeatureBaseline
from app.analytics.content_intelligence_context import (
    ContentIntelligenceContext,
    ContentIntelligenceContextNotFoundError,
    GetContentIntelligenceContext,
)
from app.api.dependencies import (
    get_content_intelligence_context,
    get_development_creator_id,
)

router = APIRouter(prefix="/api/v1/content", tags=["content-intelligence"])


class MetricEvidenceResponse(BaseModel):
    metric_name: str
    first_value: Decimal
    first_observed_at: datetime
    latest_value: Decimal
    latest_observed_at: datetime
    absolute_change: Decimal
    observation_count: int


class ContentFeatureFactsResponse(BaseModel):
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


class ContentFeatureBaselineContextResponse(BaseModel):
    id: UUID
    version: int
    schema_version: str
    features: ContentFeatureFactsResponse
    created_at: datetime


class TranscriptEvidenceSummaryResponse(BaseModel):
    included_transcript_count: int
    character_count_total: int
    non_whitespace_character_count_total: int
    line_count_total: int
    whitespace_delimited_token_count_total: int


class VisualObservationEvidenceSummaryResponse(BaseModel):
    included_observation_count: int
    contributing_media_asset_count: int
    observation_kind_counts: dict[str, int]


class ContentIntelligenceContextResponse(BaseModel):
    content_item_id: UUID
    metrics: list[MetricEvidenceResponse]
    latest_feature_baseline: ContentFeatureBaselineContextResponse | None
    transcript_evidence: TranscriptEvidenceSummaryResponse
    visual_observation_evidence: VisualObservationEvidenceSummaryResponse


@router.get(
    "/{content_item_id}/intelligence-context",
    response_model=ContentIntelligenceContextResponse,
)
async def get_intelligence_context(
    content_item_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        GetContentIntelligenceContext,
        Depends(get_content_intelligence_context),
    ],
) -> ContentIntelligenceContextResponse:
    try:
        context = await service.execute(creator_id, content_item_id)
    except ContentIntelligenceContextNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Content item not found",
        ) from error
    return _response(context)


def _response(context: ContentIntelligenceContext) -> ContentIntelligenceContextResponse:
    return ContentIntelligenceContextResponse(
        content_item_id=context.content_item_id,
        metrics=[MetricEvidenceResponse(**item.__dict__) for item in context.metrics],
        latest_feature_baseline=(
            None
            if context.latest_feature_baseline is None
            else _feature_baseline_response(context.latest_feature_baseline)
        ),
        transcript_evidence=TranscriptEvidenceSummaryResponse(
            **context.transcript_evidence.__dict__
        ),
        visual_observation_evidence=VisualObservationEvidenceSummaryResponse(
            **context.visual_observation_evidence.__dict__
        ),
    )


def _feature_baseline_response(
    baseline: ContentFeatureBaseline,
) -> ContentFeatureBaselineContextResponse:
    return ContentFeatureBaselineContextResponse(
        id=baseline.id,
        version=baseline.version,
        schema_version=baseline.schema_version,
        features=ContentFeatureFactsResponse.model_validate(baseline.features),
        created_at=baseline.created_at,
    )
