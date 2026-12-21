"""Versioned deterministic content features derived from canonical content only."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from app.content.transcripts import ContentTranscript, transcript_evidence

CONTENT_FEATURE_BASELINE_SCHEMA_VERSION = "3"

_HASHTAG_PATTERN = re.compile(r"(?<!\w)#\w+")
_MENTION_PATTERN = re.compile(r"(?<!\w)@\w+")


class AudioClassification(StrEnum):
    UNKNOWN = "unknown"
    NO_AUDIO = "no_audio"
    SILENCE_OR_UNCLASSIFIED = "silence_or_unclassified"
    SPEECH = "speech"
    MUSIC = "music"
    SPEECH_AND_MUSIC = "speech_and_music"


@dataclass(frozen=True)
class MediaProbe:
    duration_ms: int | None
    has_video: bool
    has_audio: bool
    width: int | None
    height: int | None
    fps: Decimal | None


@dataclass(frozen=True)
class AudioStructure:
    classification: AudioClassification
    speech_duration_ms: int | None = None
    music_duration_ms: int | None = None
    silence_duration_ms: int | None = None
    speech_ratio: Decimal | None = None
    music_ratio: Decimal | None = None


@dataclass(frozen=True)
class VideoStructure:
    cut_count: int | None
    cuts_per_minute: Decimal | None
    scene_threshold: Decimal | None


@dataclass(frozen=True)
class MediaStructureAnalysis:
    probe: MediaProbe
    audio: AudioStructure
    video: VideoStructure
    analyzer_version: str


@dataclass(frozen=True)
class CanonicalMediaAsset:
    id: UUID
    storage_key: str
    media_kind: str
    content_type: str
    byte_size: int = 0
    sha256: str = ""


@dataclass(frozen=True)
class MediaAnalysisSourceSnapshot:
    """Canonical identity of the video bytes selected for local analysis."""

    media_asset_id: UUID | None
    storage_key: str | None
    sha256: str | None
    byte_size: int | None
    content_type: str | None


class MediaStructureAnalyzer(Protocol):
    async def analyze(
        self, media_assets: tuple[CanonicalMediaAsset, ...]
    ) -> MediaStructureAnalysis | None: ...


@dataclass(frozen=True)
class CanonicalContentFeatures:
    """Canonical facts used for deterministic feature extraction."""

    caption: str | None
    duration_seconds: Decimal | None
    published_at: datetime | None
    transcripts: tuple[ContentTranscript, ...] = ()
    visual_observations: tuple[CanonicalVisualObservation, ...] = ()
    media_assets: tuple[CanonicalMediaAsset, ...] = ()
    media_structure_analysis: MediaStructureAnalysis | None = None


@dataclass(frozen=True)
class CanonicalVisualObservation:
    """Safe canonical facts used for structural visual counts."""

    media_asset_id: UUID
    observation_kind: str


@dataclass(frozen=True)
class ContentFeatureBaseline:
    id: UUID
    content_item_id: UUID
    version: int
    schema_version: str
    features: dict[str, object]
    created_at: datetime


class ContentFeatureBaselineRepository(Protocol):
    async def load_media_assets_for_analysis(
        self, creator_id: UUID, content_item_id: UUID
    ) -> tuple[CanonicalMediaAsset, ...] | None: ...

    async def lock_and_load_content_for_persistence(
        self, creator_id: UUID, content_item_id: UUID
    ) -> CanonicalContentFeatures | None: ...

    async def next_version(self, content_item_id: UUID) -> int: ...

    async def create(
        self,
        content_item_id: UUID,
        version: int,
        schema_version: str,
        features: dict[str, object],
    ) -> ContentFeatureBaseline: ...


class ContentFeatureBaselineReadRepository(Protocol):
    async def latest(
        self, creator_id: UUID, content_item_id: UUID
    ) -> ContentFeatureBaseline | None: ...


class ContentFeatureBaselineNotFoundError(Exception):
    """Raised when a canonical content item is absent or not creator-owned."""


class MediaStructureAnalysisError(Exception):
    """Raised when deterministic external media analysis cannot complete safely."""


class MediaAnalysisSourceChangedError(Exception):
    """Raised when the canonical video source changes while analysis is running."""


class ContentFeatureBaselineUnitOfWork(Protocol):
    @property
    def content_feature_baselines(self) -> ContentFeatureBaselineRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...


class BuildContentFeatureBaseline:
    def __init__(
        self,
        unit_of_work: ContentFeatureBaselineUnitOfWork,
        media_structure_analyzer: MediaStructureAnalyzer | None = None,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._media_structure_analyzer = media_structure_analyzer

    async def execute(self, creator_id: UUID, content_item_id: UUID) -> ContentFeatureBaseline:
        """Read canonical facts, analyze externally, then persist in a fresh UoW."""
        async with self._unit_of_work:
            repository = self._unit_of_work.content_feature_baselines
            media_assets = await repository.load_media_assets_for_analysis(
                creator_id, content_item_id
            )
            if media_assets is None:
                raise ContentFeatureBaselineNotFoundError
        source_snapshot = media_analysis_source_snapshot(media_assets)

        analysis = None
        if self._media_structure_analyzer is not None and media_assets:
            analysis = await self._media_structure_analyzer.analyze(
                media_assets
            )

        async with self._unit_of_work:
            repository = self._unit_of_work.content_feature_baselines
            current_features = await repository.lock_and_load_content_for_persistence(
                creator_id, content_item_id
            )
            if current_features is None:
                raise ContentFeatureBaselineNotFoundError
            if media_analysis_source_snapshot(current_features.media_assets) != source_snapshot:
                raise MediaAnalysisSourceChangedError
            current_features = replace(current_features, media_structure_analysis=analysis)
            version = await repository.next_version(content_item_id)
            baseline = await repository.create(
                content_item_id,
                version,
                CONTENT_FEATURE_BASELINE_SCHEMA_VERSION,
                extract_content_features(current_features),
            )
            await self._unit_of_work.commit()
        return baseline


def media_analysis_source_snapshot(
    media_assets: tuple[CanonicalMediaAsset, ...],
) -> MediaAnalysisSourceSnapshot:
    """Return the immutable identity of the deterministically selected video source."""

    asset = next((item for item in media_assets if item.media_kind == "video"), None)
    if asset is None:
        return MediaAnalysisSourceSnapshot(None, None, None, None, None)
    return MediaAnalysisSourceSnapshot(
        asset.id,
        asset.storage_key,
        asset.sha256,
        asset.byte_size,
        asset.content_type,
    )


class GetLatestContentFeatureBaseline:
    def __init__(self, repository: ContentFeatureBaselineReadRepository) -> None:
        self._repository = repository

    async def execute(
        self, creator_id: UUID, content_item_id: UUID
    ) -> ContentFeatureBaseline | None:
        return await self._repository.latest(creator_id, content_item_id)


def extract_content_features(content: CanonicalContentFeatures) -> dict[str, object]:
    """Extract exact, provider-neutral facts; text counts use the listed regexes."""

    caption = content.caption or ""
    transcript_facts = tuple(transcript_evidence(item) for item in content.transcripts)
    visual_kinds = {item.observation_kind for item in content.visual_observations}
    analysis = content.media_structure_analysis
    return {
        "schema_version": CONTENT_FEATURE_BASELINE_SCHEMA_VERSION,
        "caption_present": content.caption is not None,
        "caption_length": len(caption),
        "hashtag_count": len(_HASHTAG_PATTERN.findall(caption)),
        "mention_count": len(_MENTION_PATTERN.findall(caption)),
        "duration_seconds": None
        if content.duration_seconds is None
        else str(content.duration_seconds),
        "published_at_present": content.published_at is not None,
        "transcript_present": bool(transcript_facts),
        "transcript_count": len(transcript_facts),
        "transcript_character_count_total": sum(item.character_count for item in transcript_facts),
        "transcript_non_whitespace_character_count_total": sum(
            item.non_whitespace_character_count for item in transcript_facts
        ),
        "transcript_line_count_total": sum(item.line_count for item in transcript_facts),
        "transcript_whitespace_delimited_token_count_total": sum(
            item.whitespace_delimited_token_count for item in transcript_facts
        ),
        "visual_evidence_present": bool(content.visual_observations),
        "visual_observation_count": len(content.visual_observations),
        "visual_contributing_media_asset_count": len(
            {item.media_asset_id for item in content.visual_observations}
        ),
        "visual_observation_kind_count": len(visual_kinds),
        "media_structure": _media_structure_payload(analysis),
        "audio_structure": _audio_structure_payload(analysis),
        "video_structure": _video_structure_payload(analysis),
    }


def _media_structure_payload(analysis: MediaStructureAnalysis | None) -> dict[str, object]:
    if analysis is None:
        return {
            "duration_ms": None,
            "has_video": None,
            "has_audio": None,
            "width": None,
            "height": None,
            "fps": None,
            "analyzer_version": None,
        }
    return {
        "duration_ms": analysis.probe.duration_ms,
        "has_video": analysis.probe.has_video,
        "has_audio": analysis.probe.has_audio,
        "width": analysis.probe.width,
        "height": analysis.probe.height,
        "fps": None if analysis.probe.fps is None else str(analysis.probe.fps),
        "analyzer_version": analysis.analyzer_version,
    }


def _audio_structure_payload(analysis: MediaStructureAnalysis | None) -> dict[str, object]:
    audio = None if analysis is None else analysis.audio
    return {
        "classification": AudioClassification.UNKNOWN if audio is None else audio.classification,
        "speech_duration_ms": None if audio is None else audio.speech_duration_ms,
        "music_duration_ms": None if audio is None else audio.music_duration_ms,
        "silence_duration_ms": None if audio is None else audio.silence_duration_ms,
        "speech_ratio": (
            None if audio is None or audio.speech_ratio is None else str(audio.speech_ratio)
        ),
        "music_ratio": (
            None if audio is None or audio.music_ratio is None else str(audio.music_ratio)
        ),
    }


def _video_structure_payload(analysis: MediaStructureAnalysis | None) -> dict[str, object]:
    video = None if analysis is None else analysis.video
    return {
        "cut_count": None if video is None else video.cut_count,
        "cuts_per_minute": None
        if video is None or video.cuts_per_minute is None
        else str(video.cuts_per_minute),
        "scene_threshold": None
        if video is None or video.scene_threshold is None
        else str(video.scene_threshold),
    }
