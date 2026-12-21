import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from types import TracebackType
from typing import cast
from uuid import UUID

import pytest

from app.analytics.content_feature_baselines import (
    CONTENT_FEATURE_BASELINE_SCHEMA_VERSION,
    AudioClassification,
    AudioStructure,
    BuildContentFeatureBaseline,
    CanonicalContentFeatures,
    CanonicalMediaAsset,
    CanonicalVisualObservation,
    ContentFeatureBaseline,
    ContentFeatureBaselineNotFoundError,
    GetLatestContentFeatureBaseline,
    MediaAnalysisSourceChangedError,
    MediaProbe,
    MediaStructureAnalysis,
    MediaStructureAnalysisError,
    VideoStructure,
    extract_content_features,
)
from app.content.transcripts import ContentTranscript
from app.infrastructure.ffmpeg_media_intelligence import MediaAnalysisDeadlineExceededError

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
BASELINE_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
NOW = datetime(2026, 9, 8, tzinfo=UTC)


class FakeBaselineRepository:
    def __init__(self, content: CanonicalContentFeatures | None) -> None:
        self.content = content
        self.persisted_content: CanonicalContentFeatures | None | object = _UNSET
        self.created: list[ContentFeatureBaseline] = []
        self.reads = 0
        self.locks = 0

    async def load_media_assets_for_analysis(
        self, creator_id: UUID, content_item_id: UUID
    ) -> tuple[CanonicalMediaAsset, ...] | None:
        self.reads += 1
        assert creator_id == CREATOR_ID
        assert content_item_id == CONTENT_ID
        return None if self.content is None else self.content.media_assets

    async def lock_and_load_content_for_persistence(
        self, creator_id: UUID, content_item_id: UUID
    ) -> CanonicalContentFeatures | None:
        self.locks += 1
        assert creator_id == CREATOR_ID
        assert content_item_id == CONTENT_ID
        if self.persisted_content is _UNSET:
            return self.content
        return cast(CanonicalContentFeatures | None, self.persisted_content)

    async def next_version(self, content_item_id: UUID) -> int:
        assert content_item_id == CONTENT_ID
        return len(self.created) + 1

    async def create(
        self,
        content_item_id: UUID,
        version: int,
        schema_version: str,
        features: dict[str, object],
    ) -> ContentFeatureBaseline:
        baseline = ContentFeatureBaseline(
            id=BASELINE_ID,
            content_item_id=content_item_id,
            version=version,
            schema_version=schema_version,
            features=features,
            created_at=NOW,
        )
        self.created.append(baseline)
        return baseline

    async def latest(
        self, creator_id: UUID, content_item_id: UUID
    ) -> ContentFeatureBaseline | None:
        assert creator_id == CREATOR_ID
        assert content_item_id == CONTENT_ID
        return self.created[-1] if self.created else None


class FakeUnitOfWork:
    def __init__(
        self,
        content: CanonicalContentFeatures | None = None,
        repository: FakeBaselineRepository | None = None,
    ) -> None:
        self.content_feature_baselines = (
            FakeBaselineRepository(content) if repository is None else repository
        )
        self.committed = False
        self.active = False
        self.entries = 0

    async def __aenter__(self) -> "FakeUnitOfWork":
        self.active = True
        self.entries += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.active = False
        return None

    async def commit(self) -> None:
        self.committed = True


_UNSET = object()


def test_extract_content_features_is_deterministic_and_decimal_preserving() -> None:
    features = extract_content_features(
        CanonicalContentFeatures(
            caption="Caption #first #second @creator @friend",
            duration_seconds=Decimal("12.500"),
            published_at=NOW,
        )
    )

    assert features == {
        "schema_version": "3",
        "caption_present": True,
        "caption_length": 39,
        "hashtag_count": 2,
        "mention_count": 2,
        "duration_seconds": "12.500",
        "published_at_present": True,
        "transcript_present": False,
        "transcript_count": 0,
        "transcript_character_count_total": 0,
        "transcript_non_whitespace_character_count_total": 0,
        "transcript_line_count_total": 0,
        "transcript_whitespace_delimited_token_count_total": 0,
        "visual_evidence_present": False,
        "visual_observation_count": 0,
        "visual_contributing_media_asset_count": 0,
        "visual_observation_kind_count": 0,
        "media_structure": {
            "duration_ms": None,
            "has_video": None,
            "has_audio": None,
            "width": None,
            "height": None,
            "fps": None,
            "analyzer_version": None,
        },
        "audio_structure": {
            "classification": AudioClassification.UNKNOWN,
            "speech_duration_ms": None,
            "music_duration_ms": None,
            "silence_duration_ms": None,
            "speech_ratio": None,
            "music_ratio": None,
        },
        "video_structure": {
            "cut_count": None,
            "cuts_per_minute": None,
            "scene_threshold": None,
        },
    }

    empty_caption_features = extract_content_features(CanonicalContentFeatures("", None, None))
    assert empty_caption_features["caption_present"] is True
    assert empty_caption_features["caption_length"] == 0
    assert empty_caption_features["duration_seconds"] is None
    assert empty_caption_features["published_at_present"] is False


def test_extract_content_features_normalizes_only_safe_transcript_and_visual_structure() -> None:
    transcript = ContentTranscript(
        id=UUID(int=10),
        media_asset_id=UUID(int=11),
        language="en",
        text="Hi\nмир",
        sha256="a" * 64,
        created_at=NOW,
    )
    features = extract_content_features(
        CanonicalContentFeatures(
            caption=None,
            duration_seconds=None,
            published_at=None,
            transcripts=(transcript,),
            visual_observations=(
                CanonicalVisualObservation(UUID(int=11), "scene"),
                CanonicalVisualObservation(UUID(int=12), "cut"),
                CanonicalVisualObservation(UUID(int=12), "scene"),
            ),
        )
    )

    assert features["transcript_present"] is True
    assert features["transcript_count"] == 1
    assert features["transcript_character_count_total"] == 6
    assert features["transcript_non_whitespace_character_count_total"] == 5
    assert features["transcript_line_count_total"] == 2
    assert features["transcript_whitespace_delimited_token_count_total"] == 2
    assert features["visual_evidence_present"] is True
    assert features["visual_observation_count"] == 3
    assert features["visual_contributing_media_asset_count"] == 2
    assert features["visual_observation_kind_count"] == 2
    assert "text" not in features and "observation" not in features


@pytest.mark.parametrize(
    "audio",
    (
        AudioStructure(AudioClassification.SPEECH, speech_duration_ms=8_000),
        AudioStructure(AudioClassification.MUSIC, music_duration_ms=8_000),
        AudioStructure(
            AudioClassification.SPEECH_AND_MUSIC,
            speech_duration_ms=4_000,
            music_duration_ms=4_000,
        ),
        AudioStructure(AudioClassification.SILENCE_OR_UNCLASSIFIED, silence_duration_ms=8_000),
    ),
)
def test_extract_content_features_maps_typed_media_audio_and_video_structure(
    audio: AudioStructure,
) -> None:
    analysis = MediaStructureAnalysis(
        MediaProbe(12_000, True, True, 1080, 1920, Decimal("30")),
        audio,
        VideoStructure(4, Decimal("20"), Decimal("0.30")),
        "test-media-v1",
    )

    features = extract_content_features(
        CanonicalContentFeatures(None, None, None, media_structure_analysis=analysis)
    )

    assert features["schema_version"] == "3"
    assert features["media_structure"] == {
        "duration_ms": 12_000,
        "has_video": True,
        "has_audio": True,
        "width": 1080,
        "height": 1920,
        "fps": "30",
        "analyzer_version": "test-media-v1",
    }
    audio_features = cast(dict[str, object], features["audio_structure"])
    assert audio_features["classification"] == audio.classification
    assert features["video_structure"] == {
        "cut_count": 4,
        "cuts_per_minute": "20",
        "scene_threshold": "0.30",
    }


def test_extract_content_features_maps_no_audio_media() -> None:
    analysis = MediaStructureAnalysis(
        MediaProbe(0, True, False, 1080, 1920, None),
        AudioStructure(AudioClassification.NO_AUDIO),
        VideoStructure(0, Decimal(0), Decimal("0.30")),
        "test-media-v1",
    )

    features = extract_content_features(
        CanonicalContentFeatures(None, None, None, media_structure_analysis=analysis)
    )

    media_features = cast(dict[str, object], features["media_structure"])
    audio_features = cast(dict[str, object], features["audio_structure"])
    video_features = cast(dict[str, object], features["video_structure"])
    assert media_features["has_audio"] is False
    assert audio_features["classification"] == AudioClassification.NO_AUDIO
    assert video_features["cuts_per_minute"] == "0"


@pytest.mark.asyncio
async def test_build_content_feature_baseline_uses_provider_neutral_media_analyzer() -> None:
    analysis = MediaStructureAnalysis(
        MediaProbe(1_000, True, False, 720, 1280, Decimal("30")),
        AudioStructure(AudioClassification.NO_AUDIO),
        VideoStructure(1, Decimal("60"), Decimal("0.30")),
        "fake-media-v1",
    )

    class Analyzer:
        async def analyze(
            self, media_assets: tuple[CanonicalMediaAsset, ...]
        ) -> MediaStructureAnalysis | None:
            assert not unit_of_work.active
            assert unit_of_work.content_feature_baselines.reads == 1
            assert unit_of_work.content_feature_baselines.locks == 0
            assert [item.id for item in media_assets] == [UUID(int=9)]
            return analysis

    unit_of_work = FakeUnitOfWork(
        CanonicalContentFeatures(
            "#reel",
            Decimal("1"),
            NOW,
            media_assets=(
                CanonicalMediaAsset(UUID(int=9), "opaque/video.mp4", "video", "video/mp4"),
            ),
        )
    )

    baseline = await BuildContentFeatureBaseline(unit_of_work, Analyzer()).execute(
        CREATOR_ID, CONTENT_ID
    )

    media_features = cast(dict[str, object], baseline.features["media_structure"])
    audio_features = cast(dict[str, object], baseline.features["audio_structure"])
    assert media_features["analyzer_version"] == "fake-media-v1"
    assert audio_features["classification"] == AudioClassification.NO_AUDIO
    assert unit_of_work.entries == 2
    assert unit_of_work.content_feature_baselines.locks == 1


@pytest.mark.asyncio
async def test_media_source_change_after_analysis_does_not_persist_stale_baseline() -> None:
    source_one = CanonicalContentFeatures(
        "#reel",
        Decimal("1"),
        NOW,
        media_assets=(
            CanonicalMediaAsset(
                UUID(int=9), "opaque/first.mp4", "video", "video/mp4", 100, "a" * 64
            ),
        ),
    )
    source_two = CanonicalContentFeatures(
        "#reel",
        Decimal("1"),
        NOW,
        media_assets=(
            CanonicalMediaAsset(
                UUID(int=10), "opaque/second.mp4", "video", "video/mp4", 200, "b" * 64
            ),
        ),
    )
    unit_of_work = FakeUnitOfWork(source_one)
    unit_of_work.content_feature_baselines.persisted_content = source_two

    class Analyzer:
        async def analyze(
            self, media_assets: tuple[CanonicalMediaAsset, ...]
        ) -> MediaStructureAnalysis | None:
            assert [item.sha256 for item in media_assets] == ["a" * 64]
            return None

    with pytest.raises(MediaAnalysisSourceChangedError):
        await BuildContentFeatureBaseline(unit_of_work, Analyzer()).execute(CREATOR_ID, CONTENT_ID)

    assert unit_of_work.entries == 2
    assert unit_of_work.content_feature_baselines.locks == 1
    assert unit_of_work.content_feature_baselines.created == []


@pytest.mark.asyncio
async def test_phase_three_rebuilds_current_non_media_features_after_analysis() -> None:
    asset = CanonicalMediaAsset(
        UUID(int=9), "opaque/video.mp4", "video", "video/mp4", 100, "a" * 64
    )
    initial = CanonicalContentFeatures(
        "old #caption",
        Decimal("1"),
        NOW,
        transcripts=(
            ContentTranscript(UUID(int=10), asset.id, "en", "old", "b" * 64, NOW),
        ),
        visual_observations=(CanonicalVisualObservation(asset.id, "scene"),),
        media_assets=(asset,),
    )
    current = CanonicalContentFeatures(
        "current #caption @creator",
        Decimal("1"),
        NOW,
        transcripts=(
            ContentTranscript(
                UUID(int=11), asset.id, "en", "current\ntranscript", "c" * 64, NOW
            ),
        ),
        visual_observations=(
            CanonicalVisualObservation(asset.id, "scene"),
            CanonicalVisualObservation(asset.id, "cut"),
        ),
        media_assets=(asset,),
    )
    analysis = MediaStructureAnalysis(
        MediaProbe(1_000, True, False, 720, 1280, Decimal("30")),
        AudioStructure(AudioClassification.NO_AUDIO),
        VideoStructure(1, Decimal("60"), Decimal("0.30")),
        "analysis-from-phase-two",
    )
    unit_of_work = FakeUnitOfWork(initial)
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowAnalyzer:
        async def analyze(
            self, media_assets: tuple[CanonicalMediaAsset, ...]
        ) -> MediaStructureAnalysis | None:
            started.set()
            await release.wait()
            return analysis

    task = asyncio.create_task(
        BuildContentFeatureBaseline(unit_of_work, SlowAnalyzer()).execute(CREATOR_ID, CONTENT_ID)
    )
    await started.wait()
    unit_of_work.content_feature_baselines.content = current
    release.set()
    baseline = await task

    assert baseline.features["caption_length"] == len("current #caption @creator")
    assert baseline.features["mention_count"] == 1
    assert baseline.features["transcript_character_count_total"] == len("current\ntranscript")
    assert baseline.features["transcript_line_count_total"] == 2
    assert baseline.features["visual_observation_count"] == 2
    media = cast(dict[str, object], baseline.features["media_structure"])
    assert media["analyzer_version"] == "analysis-from-phase-two"


@pytest.mark.asyncio
async def test_content_ownership_is_revalidated_before_persisting_analysis() -> None:
    content = CanonicalContentFeatures(
        "#reel",
        Decimal("1"),
        NOW,
        media_assets=(
            CanonicalMediaAsset(
                UUID(int=9), "opaque/first.mp4", "video", "video/mp4", 100, "a" * 64
            ),
        ),
    )
    unit_of_work = FakeUnitOfWork(content)
    unit_of_work.content_feature_baselines.persisted_content = None

    class Analyzer:
        async def analyze(
            self, media_assets: tuple[CanonicalMediaAsset, ...]
        ) -> MediaStructureAnalysis | None:
            return None

    with pytest.raises(ContentFeatureBaselineNotFoundError):
        await BuildContentFeatureBaseline(unit_of_work, Analyzer()).execute(CREATOR_ID, CONTENT_ID)

    assert unit_of_work.entries == 2
    assert unit_of_work.content_feature_baselines.created == []


@pytest.mark.asyncio
async def test_out_of_order_media_analysis_cannot_persist_old_source_as_latest() -> None:
    source_one = CanonicalContentFeatures(
        "#reel",
        Decimal("1"),
        NOW,
        media_assets=(
            CanonicalMediaAsset(
                UUID(int=9), "opaque/first.mp4", "video", "video/mp4", 100, "a" * 64
            ),
        ),
    )
    source_two = CanonicalContentFeatures(
        "#reel",
        Decimal("1"),
        NOW,
        media_assets=(
            CanonicalMediaAsset(
                UUID(int=10), "opaque/second.mp4", "video", "video/mp4", 200, "b" * 64
            ),
        ),
    )
    repository = FakeBaselineRepository(source_one)
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowAnalyzer:
        async def analyze(
            self, media_assets: tuple[CanonicalMediaAsset, ...]
        ) -> MediaStructureAnalysis | None:
            started.set()
            await release.wait()
            return None

    first_task = asyncio.create_task(
        BuildContentFeatureBaseline(FakeUnitOfWork(repository=repository), SlowAnalyzer()).execute(
            CREATOR_ID, CONTENT_ID
        )
    )
    await started.wait()
    repository.content = source_two
    second = await BuildContentFeatureBaseline(FakeUnitOfWork(repository=repository)).execute(
        CREATOR_ID, CONTENT_ID
    )
    release.set()

    with pytest.raises(MediaAnalysisSourceChangedError):
        await first_task

    assert second.version == 1
    assert [item.version for item in repository.created] == [1]


@pytest.mark.asyncio
async def test_media_analysis_failure_does_not_persist_a_baseline() -> None:
    class FailingAnalyzer:
        async def analyze(
            self, media_assets: tuple[CanonicalMediaAsset, ...]
        ) -> MediaStructureAnalysis | None:
            raise MediaStructureAnalysisError

    unit_of_work = FakeUnitOfWork(
        CanonicalContentFeatures(
            "#reel",
            Decimal("1"),
            NOW,
            media_assets=(
                CanonicalMediaAsset(UUID(int=9), "opaque/video.mp4", "video", "video/mp4"),
            ),
        )
    )

    with pytest.raises(MediaStructureAnalysisError):
        await BuildContentFeatureBaseline(unit_of_work, FailingAnalyzer()).execute(
            CREATOR_ID, CONTENT_ID
        )

    assert unit_of_work.entries == 1
    assert not unit_of_work.committed
    assert unit_of_work.content_feature_baselines.created == []


@pytest.mark.asyncio
async def test_media_analysis_deadline_failure_does_not_persist_a_baseline() -> None:
    class DeadlineAnalyzer:
        async def analyze(
            self, media_assets: tuple[CanonicalMediaAsset, ...]
        ) -> MediaStructureAnalysis | None:
            raise MediaAnalysisDeadlineExceededError("internal timeout details")

    unit_of_work = FakeUnitOfWork(
        CanonicalContentFeatures(
            "#reel",
            Decimal("1"),
            NOW,
            media_assets=(
                CanonicalMediaAsset(UUID(int=9), "opaque/video.mp4", "video", "video/mp4"),
            ),
        )
    )

    with pytest.raises(MediaAnalysisDeadlineExceededError):
        await BuildContentFeatureBaseline(unit_of_work, DeadlineAnalyzer()).execute(
            CREATOR_ID, CONTENT_ID
        )

    assert not unit_of_work.committed
    assert unit_of_work.content_feature_baselines.created == []


@pytest.mark.asyncio
async def test_build_content_feature_baseline_persists_versioned_canonical_features() -> None:
    unit_of_work = FakeUnitOfWork(CanonicalContentFeatures("#reel @creator", Decimal("3.250"), NOW))

    baseline = await BuildContentFeatureBaseline(unit_of_work).execute(CREATOR_ID, CONTENT_ID)

    assert unit_of_work.committed
    assert baseline.version == 1
    assert baseline.schema_version == CONTENT_FEATURE_BASELINE_SCHEMA_VERSION
    assert baseline.features == {
        "schema_version": "3",
        "caption_present": True,
        "caption_length": 14,
        "hashtag_count": 1,
        "mention_count": 1,
        "duration_seconds": "3.250",
        "published_at_present": True,
        "transcript_present": False,
        "transcript_count": 0,
        "transcript_character_count_total": 0,
        "transcript_non_whitespace_character_count_total": 0,
        "transcript_line_count_total": 0,
        "transcript_whitespace_delimited_token_count_total": 0,
        "visual_evidence_present": False,
        "visual_observation_count": 0,
        "visual_contributing_media_asset_count": 0,
        "visual_observation_kind_count": 0,
        "media_structure": {
            "duration_ms": None,
            "has_video": None,
            "has_audio": None,
            "width": None,
            "height": None,
            "fps": None,
            "analyzer_version": None,
        },
        "audio_structure": {
            "classification": AudioClassification.UNKNOWN,
            "speech_duration_ms": None,
            "music_duration_ms": None,
            "silence_duration_ms": None,
            "speech_ratio": None,
            "music_ratio": None,
        },
        "video_structure": {
            "cut_count": None,
            "cuts_per_minute": None,
            "scene_threshold": None,
        },
    }
    assert (
        await GetLatestContentFeatureBaseline(unit_of_work.content_feature_baselines).execute(
            CREATOR_ID, CONTENT_ID
        )
        == baseline
    )


@pytest.mark.asyncio
async def test_build_content_feature_baseline_rejects_absent_or_unowned_content() -> None:
    unit_of_work = FakeUnitOfWork(None)

    with pytest.raises(ContentFeatureBaselineNotFoundError):
        await BuildContentFeatureBaseline(unit_of_work).execute(CREATOR_ID, CONTENT_ID)

    assert not unit_of_work.committed
    assert unit_of_work.content_feature_baselines.created == []
