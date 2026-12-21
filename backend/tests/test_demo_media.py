import shutil
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from app.analytics.content_feature_baselines import (
    AudioClassification,
    CanonicalMediaAsset,
    MediaStructureAnalysis,
)
from app.analytics.creator_feature_performance_patterns import (
    ContentFeaturePerformanceInput,
    LatestMetricValue,
    build_feature_performance_patterns,
)
from app.dev.demo_media import (
    DEMO_MEDIA_FIXTURES,
    fixture_metadata,
    fixture_storage_key,
    generate_demo_media,
)
from app.dev.seed_demo import (
    DEMO_METRIC_OBSERVATION_AGES_DAYS,
    DEMO_NOW,
    METRIC_CHANGES,
    METRICS,
    demo_metric_observed_at,
    demo_metric_value,
)
from app.infrastructure.ffmpeg_media_intelligence import (
    FfmpegMediaStructureAnalyzer,
    LocalFilesystemMediaAssetSource,
)


def test_demo_metric_schedule_is_temporally_valid_and_cumulative() -> None:
    published_at = datetime(2026, 8, 27, tzinfo=UTC)

    observations = [
        demo_metric_observed_at(published_at, index)
        for index in range(len(DEMO_METRIC_OBSERVATION_AGES_DAYS))
    ]

    assert observations == sorted(observations)
    assert all(observed_at >= published_at for observed_at in observations)
    assert observations[-1] <= DEMO_NOW
    assert [
        (observed_at - published_at).days for observed_at in observations
    ] == list(DEMO_METRIC_OBSERVATION_AGES_DAYS)
    assert all(change > 0 for row in METRIC_CHANGES for change in row[:-1])


def test_demo_performance_is_not_uniformly_aligned_with_major_media_splits() -> None:
    inputs = tuple(
        ContentFeaturePerformanceInput(
            UUID(int=index + 1),
            UUID(int=100 + index),
            1,
            "3",
            {
                "media_structure": {
                    "duration_ms": fixture.duration_seconds * 1_000,
                    "has_audio": fixture.has_audio,
                },
                "video_structure": {
                    "cuts_per_minute": str(
                        Decimal(fixture.scene_count - 1) * 60 / fixture.duration_seconds
                    )
                },
                "audio_structure": {"classification": "unknown"},
                "transcript_whitespace_delimited_token_count_total": index % 5,
                "transcript_line_count_total": index % 5,
                "visual_observation_count": index % 3,
                "visual_observation_kind_count": index % 3,
            },
            tuple(
                LatestMetricValue(
                    metric,
                    demo_metric_value(index, metric_index, 1),
                    DEMO_NOW,
                    UUID(int=1_000 + index * len(METRICS) + metric_index),
                )
                for metric_index, metric in enumerate(METRICS)
            ),
        )
        for index, fixture in enumerate(DEMO_MEDIA_FIXTURES)
    )
    patterns = build_feature_performance_patterns(inputs)

    for feature_name in ("duration_ms", "cuts_per_minute", "has_audio"):
        directions = {
            pattern.direction
            for pattern in patterns
            if pattern.feature_name == feature_name and pattern.status == "usable"
        }
        assert len(directions) >= 2

    metric_rankings = {
        tuple(
            sorted(
                range(len(DEMO_MEDIA_FIXTURES)),
                key=lambda index: demo_metric_value(index, metric_index, 1),
            )
        )
        for metric_index in range(len(METRICS))
    }
    assert len(metric_rankings) > 1


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="FFmpeg is required for demo media fixtures"
)
@pytest.mark.asyncio
async def test_generated_demo_media_exercises_real_media_structure_analysis(
    tmp_path: Path,
) -> None:
    paths = generate_demo_media(tmp_path)
    assert len(paths) == 9
    assert generate_demo_media(tmp_path) == paths

    analyzer = FfmpegMediaStructureAnalyzer(LocalFilesystemMediaAssetSource(tmp_path))
    analyses: list[MediaStructureAnalysis] = []
    for index in range(len(DEMO_MEDIA_FIXTURES)):
        sha256, byte_size = fixture_metadata(tmp_path, index)
        analysis = await analyzer.analyze(
            (
                CanonicalMediaAsset(
                    uuid4(),
                    fixture_storage_key(index),
                    "video",
                    "video/mp4",
                    byte_size,
                    sha256,
                ),
            )
        )
        assert analysis is not None
        analyses.append(analysis)

    assert {analysis.probe.duration_ms for analysis in analyses} >= {8_000, 12_000, 16_000}
    assert {analysis.video.cut_count for analysis in analyses} >= {0, 1, 2, 3, 4}
    assert [analysis.probe.has_audio for analysis in analyses].count(True) == 5
    assert [analysis.probe.has_audio for analysis in analyses].count(False) == 4
    assert {
        analysis.audio.classification for analysis in analyses if analysis.probe.has_audio
    } == {AudioClassification.SILENCE_OR_UNCLASSIFIED}
    assert {
        analysis.audio.classification for analysis in analyses if not analysis.probe.has_audio
    } == {AudioClassification.NO_AUDIO}
