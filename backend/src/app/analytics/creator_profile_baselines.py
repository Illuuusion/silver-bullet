"""Versioned creator profile baselines built only from deterministic evidence."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from app.analytics.performance_evidence import CreatorMetricEvidence
from app.content.transcripts import ContentTranscript
from app.content.transcripts import transcript_evidence as deterministic_transcript_evidence

CREATOR_PROFILE_BASELINE_SCHEMA_VERSION = "7"
MAX_CONTENT_UNDERSTANDING_EVIDENCE = 100
MAX_OUTCOME_LEARNING_EVIDENCE = 20
MAX_TRANSCRIPT_EVIDENCE = 100
MAX_TRANSCRIPT_SOURCES = 20
MAX_VISUAL_OBSERVATION_EVIDENCE = 100
MAX_VISUAL_OBSERVATION_SOURCES = 20
CONTENT_UNDERSTANDING_FEATURE_SCHEMA_VERSIONS = frozenset({"2", "3"})


@dataclass(frozen=True)
class CreatorProfileBaseline:
    id: UUID
    creator_id: UUID
    version: int
    schema_version: str
    evidence: dict[str, object]
    created_at: datetime


@dataclass(frozen=True)
class ContentFeatureBaselineEvidence:
    """Latest deterministic feature baseline for one creator-owned content item."""

    content_item_id: UUID
    baseline_id: UUID
    version: int
    schema_version: str
    caption_present: bool
    caption_length: int
    hashtag_count: int
    mention_count: int
    duration_present: bool
    published_at_present: bool
    transcript_present: bool | None = None
    transcript_count: int | None = None
    transcript_character_count_total: int | None = None
    transcript_non_whitespace_character_count_total: int | None = None
    transcript_line_count_total: int | None = None
    transcript_whitespace_delimited_token_count_total: int | None = None
    visual_evidence_present: bool | None = None
    visual_observation_count: int | None = None
    visual_contributing_media_asset_count: int | None = None
    visual_observation_kind_count: int | None = None


@dataclass(frozen=True)
class OutcomeLearningEvidence:
    id: UUID
    content_brief_id: UUID
    outcome_snapshot_id: UUID
    what_worked: str
    what_to_change: str
    created_at: datetime


@dataclass(frozen=True)
class OutcomeLearningEvidenceBundle:
    total_count: int
    latest: tuple[OutcomeLearningEvidence, ...]


@dataclass(frozen=True)
class TranscriptEvidence:
    id: UUID
    media_asset_id: UUID
    language: str
    sha256: str
    created_at: datetime
    character_count: int
    non_whitespace_character_count: int
    line_count: int
    whitespace_delimited_token_count: int


@dataclass(frozen=True)
class VisualObservationEvidence:
    id: UUID
    media_asset_id: UUID
    observed_at_ms: int
    observation_kind: str
    sha256: str
    created_at: datetime


class CreatorProfileBaselineRepository(Protocol):
    async def lock_creator(self, creator_id: UUID) -> bool: ...
    async def next_version(self, creator_id: UUID) -> int: ...

    async def latest_content_feature_evidence(
        self, creator_id: UUID
    ) -> tuple[ContentFeatureBaselineEvidence, ...]: ...
    async def owned_content_item_count(self, creator_id: UUID) -> int: ...
    async def outcome_learning_evidence(
        self, creator_id: UUID
    ) -> OutcomeLearningEvidenceBundle: ...
    async def transcripts_for_creator(self, creator_id: UUID) -> tuple[ContentTranscript, ...]: ...
    async def visual_observations_for_creator(
        self, creator_id: UUID
    ) -> tuple[VisualObservationEvidence, ...]: ...
    async def create(
        self,
        creator_id: UUID,
        version: int,
        schema_version: str,
        evidence: dict[str, object],
    ) -> CreatorProfileBaseline: ...


class CreatorProfileBaselineReadRepository(Protocol):
    async def latest(self, creator_id: UUID) -> CreatorProfileBaseline | None: ...


class CreatorPerformanceEvidenceSource(Protocol):
    async def execute(self, creator_id: UUID) -> tuple[CreatorMetricEvidence, ...]: ...


class CreatorProfileBaselineNotFoundError(Exception):
    """Raised when the creator is absent while building a profile baseline."""


class CreatorProfileBaselineUnitOfWork(Protocol):
    @property
    def creator_profile_baselines(self) -> CreatorProfileBaselineRepository: ...

    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...
    async def commit(self) -> None: ...


class BuildCreatorProfileBaseline:
    def __init__(
        self,
        evidence: CreatorPerformanceEvidenceSource,
        unit_of_work: CreatorProfileBaselineUnitOfWork,
    ) -> None:
        self._evidence = evidence
        self._unit_of_work = unit_of_work

    async def execute(self, creator_id: UUID) -> CreatorProfileBaseline:
        async with self._unit_of_work:
            if not await self._unit_of_work.creator_profile_baselines.lock_creator(creator_id):
                raise CreatorProfileBaselineNotFoundError
            metrics = await self._evidence.execute(creator_id)
            repository = self._unit_of_work.creator_profile_baselines
            content_features = await repository.latest_content_feature_evidence(creator_id)
            owned_content_item_count = await repository.owned_content_item_count(creator_id)
            outcome_learnings = await repository.outcome_learning_evidence(creator_id)
            transcripts = await repository.transcripts_for_creator(creator_id)
            visual_observations = await repository.visual_observations_for_creator(creator_id)
            evidence_payload = _evidence_payload(
                metrics,
                content_features,
                owned_content_item_count,
                outcome_learnings,
                transcripts,
                visual_observations,
            )
            version = await repository.next_version(creator_id)
            baseline = await repository.create(
                creator_id,
                version,
                CREATOR_PROFILE_BASELINE_SCHEMA_VERSION,
                evidence_payload,
            )
            await self._unit_of_work.commit()
        return baseline


class GetLatestCreatorProfileBaseline:
    def __init__(self, repository: CreatorProfileBaselineReadRepository) -> None:
        self._repository = repository

    async def execute(self, creator_id: UUID) -> CreatorProfileBaseline | None:
        return await self._repository.latest(creator_id)


def _evidence_payload(
    metrics: tuple[CreatorMetricEvidence, ...],
    content_features: tuple[ContentFeatureBaselineEvidence, ...],
    owned_content_item_count: int,
    outcome_learnings: OutcomeLearningEvidenceBundle,
    transcripts: tuple[ContentTranscript, ...],
    visual_observations: tuple[VisualObservationEvidence, ...],
) -> dict[str, object]:
    return {
        "schema_version": CREATOR_PROFILE_BASELINE_SCHEMA_VERSION,
        "metric_distributions": [
            {
                "metric_name": item.metric_name,
                "minimum_value": str(item.minimum_value),
                "median_value": str(item.median_value),
                "maximum_value": str(item.maximum_value),
                "earliest_observed_at": item.earliest_observed_at.isoformat(),
                "latest_observed_at": item.latest_observed_at.isoformat(),
                "contributing_content_count": item.contributing_content_count,
                "observation_count": item.observation_count,
            }
            for item in metrics
        ],
        "content_feature_evidence": _content_feature_evidence_payload(content_features),
        "content_understanding_evidence": _content_understanding_evidence_payload(
            owned_content_item_count,
            content_features,
        ),
        "outcome_learning_evidence": {
            "total_count": outcome_learnings.total_count,
            "latest": [
                {
                    "learning_id": str(item.id),
                    "content_brief_id": str(item.content_brief_id),
                    "outcome_snapshot_id": str(item.outcome_snapshot_id),
                    "what_worked": item.what_worked,
                    "what_to_change": item.what_to_change,
                    "created_at": item.created_at.isoformat(),
                }
                for item in outcome_learnings.latest
            ],
        },
        "transcript_evidence": _transcript_evidence_payload(transcripts),
        "visual_observation_evidence": _visual_observation_evidence_payload(visual_observations),
    }


def _content_feature_evidence_payload(
    content_features: tuple[ContentFeatureBaselineEvidence, ...],
) -> dict[str, object]:
    ordered = tuple(sorted(content_features, key=lambda item: item.content_item_id))
    return {
        "content_items_covered": len(ordered),
        "caption_present_content_count": sum(item.caption_present for item in ordered),
        "caption_characters_total": sum(item.caption_length for item in ordered),
        "hashtag_total": sum(item.hashtag_count for item in ordered),
        "mention_total": sum(item.mention_count for item in ordered),
        "duration_present_content_count": sum(item.duration_present for item in ordered),
        "published_at_present_content_count": sum(item.published_at_present for item in ordered),
        "sources": [
            {
                "content_item_id": str(item.content_item_id),
                "baseline_id": str(item.baseline_id),
                "version": item.version,
                "schema_version": item.schema_version,
            }
            for item in ordered
        ],
    }


def _content_understanding_evidence_payload(
    owned_content_item_count: int,
    content_features: tuple[ContentFeatureBaselineEvidence, ...],
) -> dict[str, object]:
    """Aggregate bounded latest artifacts with schema-v2-compatible fields.

    Schema v3 is an additive media-structure extension of v2, so both versions provide
    the transcript and visual fields used here. ``None`` medians and ratios mean no
    compatible artifact was selected. Zeroes mean selected artifacts explicitly recorded
    no such evidence.
    """

    schema_v2 = tuple(item for item in content_features if item.schema_version == "2")
    compatible = tuple(
        sorted(
            (
                item
                for item in content_features
                if item.schema_version in CONTENT_UNDERSTANDING_FEATURE_SCHEMA_VERSIONS
            ),
            key=lambda item: item.content_item_id,
        )
    )
    selected = compatible[:MAX_CONTENT_UNDERSTANDING_EVIDENCE]
    transcript_present_count = sum(item.transcript_present is True for item in selected)
    visual_present_count = sum(item.visual_evidence_present is True for item in selected)
    return {
        "creator_owned_content_item_count": owned_content_item_count,
        "content_items_with_feature_baseline_count": len(content_features),
        "content_items_with_schema_v2_feature_evidence_count": len(schema_v2),
        "content_items_considered_count": len(selected),
        "transcript_evidence_content_count": transcript_present_count,
        "transcript_evidence_content_ratio": _ratio(transcript_present_count, len(selected)),
        "visual_evidence_content_count": visual_present_count,
        "visual_evidence_content_ratio": _ratio(visual_present_count, len(selected)),
        "median_transcript_count": _median(
            item.transcript_count for item in selected
        ),
        "median_transcript_character_count_total": _median(
            item.transcript_character_count_total for item in selected
        ),
        "median_transcript_non_whitespace_character_count_total": _median(
            item.transcript_non_whitespace_character_count_total for item in selected
        ),
        "median_transcript_line_count_total": _median(
            item.transcript_line_count_total for item in selected
        ),
        "median_transcript_whitespace_delimited_token_count_total": _median(
            item.transcript_whitespace_delimited_token_count_total for item in selected
        ),
        "median_visual_observation_count": _median(
            item.visual_observation_count for item in selected
        ),
        "median_visual_contributing_media_asset_count": _median(
            item.visual_contributing_media_asset_count for item in selected
        ),
        "median_visual_observation_kind_count": _median(
            item.visual_observation_kind_count for item in selected
        ),
    }


def _ratio(numerator: int, denominator: int) -> str | None:
    if denominator == 0:
        return None
    return str(Decimal(numerator) / Decimal(denominator))


def _median(values: Iterable[int | None]) -> str | None:
    numbers = sorted(
        item for item in values if isinstance(item, int) and not isinstance(item, bool)
    )
    if not numbers:
        return None
    midpoint = len(numbers) // 2
    if len(numbers) % 2:
        return str(numbers[midpoint])
    return str(Decimal(numbers[midpoint - 1] + numbers[midpoint]) / Decimal(2))


def _transcript_evidence_payload(
    transcripts: tuple[ContentTranscript, ...],
) -> dict[str, object]:
    evidence = tuple(_profile_transcript_evidence(transcript) for transcript in transcripts)
    return {
        "included_transcript_count": len(evidence),
        "character_count_total": sum(item.character_count for item in evidence),
        "non_whitespace_character_count_total": sum(
            item.non_whitespace_character_count for item in evidence
        ),
        "line_count_total": sum(item.line_count for item in evidence),
        "whitespace_delimited_token_count_total": sum(
            item.whitespace_delimited_token_count for item in evidence
        ),
        "newest_sources": [
            {
                "transcript_id": str(item.id),
                "media_asset_id": str(item.media_asset_id),
                "language": item.language,
                "sha256": item.sha256,
                "created_at": item.created_at.isoformat(),
            }
            for item in evidence[:MAX_TRANSCRIPT_SOURCES]
        ],
    }


def _profile_transcript_evidence(transcript: ContentTranscript) -> TranscriptEvidence:
    evidence = deterministic_transcript_evidence(transcript)
    assert evidence.language is not None
    return TranscriptEvidence(
        id=evidence.transcript_id,
        media_asset_id=evidence.media_asset_id,
        language=evidence.language,
        sha256=evidence.sha256,
        created_at=transcript.created_at,
        character_count=evidence.character_count,
        non_whitespace_character_count=evidence.non_whitespace_character_count,
        line_count=evidence.line_count,
        whitespace_delimited_token_count=evidence.whitespace_delimited_token_count,
    )


def _visual_observation_evidence_payload(
    observations: tuple[VisualObservationEvidence, ...],
) -> dict[str, object]:
    selected_observations = observations[:MAX_VISUAL_OBSERVATION_EVIDENCE]
    kind_counts = {
        kind: sum(item.observation_kind == kind for item in selected_observations)
        for kind in sorted({item.observation_kind for item in selected_observations})
    }
    return {
        "included_observation_count": len(selected_observations),
        "contributing_media_asset_count": len(
            {item.media_asset_id for item in selected_observations}
        ),
        "observation_kind_counts": kind_counts,
        "newest_sources": [
            {
                "observation_id": str(item.id),
                "media_asset_id": str(item.media_asset_id),
                "observed_at_ms": item.observed_at_ms,
                "observation_kind": item.observation_kind,
                "sha256": item.sha256,
                "created_at": item.created_at.isoformat(),
            }
            for item in selected_observations[:MAX_VISUAL_OBSERVATION_SOURCES]
        ],
    }
