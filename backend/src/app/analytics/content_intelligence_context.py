"""Provider-neutral deterministic evidence composition for one canonical content item."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.analytics.content_feature_baselines import ContentFeatureBaseline
from app.analytics.performance_evidence import (
    MetricEvidence,
    MetricObservation,
    content_metric_evidence,
)
from app.content.transcripts import ContentTranscript, transcript_evidence


@dataclass(frozen=True)
class ContentVisualObservationFact:
    """Safe canonical fields needed for deterministic visual summary counts."""

    media_asset_id: UUID
    observation_kind: str


@dataclass(frozen=True)
class ContentIntelligenceContextSource:
    metric_observations: tuple[MetricObservation, ...]
    latest_feature_baseline: ContentFeatureBaseline | None
    transcripts: tuple[ContentTranscript, ...]
    visual_observations: tuple[ContentVisualObservationFact, ...]


@dataclass(frozen=True)
class TranscriptEvidenceSummary:
    included_transcript_count: int
    character_count_total: int
    non_whitespace_character_count_total: int
    line_count_total: int
    whitespace_delimited_token_count_total: int


@dataclass(frozen=True)
class VisualObservationEvidenceSummary:
    included_observation_count: int
    contributing_media_asset_count: int
    observation_kind_counts: dict[str, int]


@dataclass(frozen=True)
class ContentIntelligenceContext:
    content_item_id: UUID
    metrics: tuple[MetricEvidence, ...]
    latest_feature_baseline: ContentFeatureBaseline | None
    transcript_evidence: TranscriptEvidenceSummary
    visual_observation_evidence: VisualObservationEvidenceSummary


class ContentIntelligenceContextNotFoundError(Exception):
    """Raised when the content item is absent or outside the creator boundary."""


class ContentIntelligenceContextRepository(Protocol):
    async def context_for_creator(
        self, creator_id: UUID, content_item_id: UUID
    ) -> ContentIntelligenceContextSource | None: ...


class GetContentIntelligenceContext:
    def __init__(self, repository: ContentIntelligenceContextRepository) -> None:
        self._repository = repository

    async def execute(self, creator_id: UUID, content_item_id: UUID) -> ContentIntelligenceContext:
        source = await self._repository.context_for_creator(creator_id, content_item_id)
        if source is None:
            raise ContentIntelligenceContextNotFoundError
        return ContentIntelligenceContext(
            content_item_id=content_item_id,
            metrics=content_metric_evidence(source.metric_observations),
            latest_feature_baseline=source.latest_feature_baseline,
            transcript_evidence=_transcript_evidence_summary(source.transcripts),
            visual_observation_evidence=_visual_observation_evidence_summary(
                source.visual_observations
            ),
        )


def _transcript_evidence_summary(
    transcripts: tuple[ContentTranscript, ...],
) -> TranscriptEvidenceSummary:
    evidence = tuple(transcript_evidence(transcript) for transcript in transcripts)
    return TranscriptEvidenceSummary(
        included_transcript_count=len(evidence),
        character_count_total=sum(item.character_count for item in evidence),
        non_whitespace_character_count_total=sum(
            item.non_whitespace_character_count for item in evidence
        ),
        line_count_total=sum(item.line_count for item in evidence),
        whitespace_delimited_token_count_total=sum(
            item.whitespace_delimited_token_count for item in evidence
        ),
    )


def _visual_observation_evidence_summary(
    observations: tuple[ContentVisualObservationFact, ...],
) -> VisualObservationEvidenceSummary:
    return VisualObservationEvidenceSummary(
        included_observation_count=len(observations),
        contributing_media_asset_count=len({item.media_asset_id for item in observations}),
        observation_kind_counts={
            kind: sum(item.observation_kind == kind for item in observations)
            for kind in sorted({item.observation_kind for item in observations})
        },
    )
