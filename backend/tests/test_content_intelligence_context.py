from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from app.analytics.content_feature_baselines import ContentFeatureBaseline
from app.analytics.content_intelligence_context import (
    ContentIntelligenceContextNotFoundError,
    ContentIntelligenceContextSource,
    ContentVisualObservationFact,
    GetContentIntelligenceContext,
)
from app.analytics.performance_evidence import MetricObservation
from app.content.transcripts import ContentTranscript

CREATOR_ID = UUID(int=1)
CONTENT_ID = UUID(int=2)
NOW = datetime(2026, 9, 11, tzinfo=UTC)


class Repository:
    def __init__(self, result: ContentIntelligenceContextSource | None) -> None:
        self.result = result
        self.calls: list[tuple[UUID, UUID]] = []

    async def context_for_creator(
        self, creator_id: UUID, content_item_id: UUID
    ) -> ContentIntelligenceContextSource | None:
        self.calls.append((creator_id, content_item_id))
        return self.result


def source() -> ContentIntelligenceContextSource:
    return ContentIntelligenceContextSource(
        metric_observations=(
            MetricObservation("views", Decimal("10"), NOW),
            MetricObservation("views", Decimal("13"), NOW.replace(hour=1)),
        ),
        latest_feature_baseline=ContentFeatureBaseline(
            UUID(int=3),
            CONTENT_ID,
            2,
            "1",
            {
                "schema_version": "1",
                "caption_present": True,
                "caption_length": 5,
                "hashtag_count": 1,
                "mention_count": 1,
                "duration_seconds": "12.000",
                "published_at_present": True,
            },
            NOW,
        ),
        transcripts=(
            ContentTranscript(UUID(int=4), UUID(int=5), "en", "Hi\nмир  \t!", "a" * 64, NOW),
            ContentTranscript(UUID(int=6), UUID(int=7), "en", "ok", "b" * 64, NOW),
        ),
        visual_observations=(
            ContentVisualObservationFact(UUID(int=5), "scene"),
            ContentVisualObservationFact(UUID(int=7), "cut"),
            ContentVisualObservationFact(UUID(int=5), "scene"),
        ),
    )


@pytest.mark.asyncio
async def test_context_composes_exact_safe_deterministic_evidence() -> None:
    repository = Repository(source())

    context = await GetContentIntelligenceContext(repository).execute(CREATOR_ID, CONTENT_ID)

    assert repository.calls == [(CREATOR_ID, CONTENT_ID)]
    assert context.metrics[0].absolute_change == Decimal("3")
    assert context.latest_feature_baseline is not None
    assert context.latest_feature_baseline.version == 2
    assert context.transcript_evidence.__dict__ == {
        "included_transcript_count": 2,
        "character_count_total": 12,
        "non_whitespace_character_count_total": 8,
        "line_count_total": 3,
        "whitespace_delimited_token_count_total": 4,
    }
    assert context.visual_observation_evidence.__dict__ == {
        "included_observation_count": 3,
        "contributing_media_asset_count": 2,
        "observation_kind_counts": {"cut": 1, "scene": 2},
    }
    assert "Hi" not in str(context)
    assert "мир" not in str(context)


@pytest.mark.asyncio
async def test_context_preserves_empty_sections_and_maps_missing_content() -> None:
    empty = ContentIntelligenceContextSource((), None, (), ())
    context = await GetContentIntelligenceContext(Repository(empty)).execute(CREATOR_ID, CONTENT_ID)

    assert context.metrics == ()
    assert context.latest_feature_baseline is None
    assert context.transcript_evidence.__dict__ == {
        "included_transcript_count": 0,
        "character_count_total": 0,
        "non_whitespace_character_count_total": 0,
        "line_count_total": 0,
        "whitespace_delimited_token_count_total": 0,
    }
    assert context.visual_observation_evidence.__dict__ == {
        "included_observation_count": 0,
        "contributing_media_asset_count": 0,
        "observation_kind_counts": {},
    }
    with pytest.raises(ContentIntelligenceContextNotFoundError):
        await GetContentIntelligenceContext(Repository(None)).execute(CREATOR_ID, CONTENT_ID)


@pytest.mark.asyncio
async def test_context_metrics_use_complete_history_beyond_one_thousand_snapshots() -> None:
    observations = tuple(
        MetricObservation(
            "views",
            Decimal(index),
            NOW.replace(microsecond=index),
        )
        for index in range(1001)
    ) + (MetricObservation("zeta", Decimal("7"), NOW.replace(hour=1)),)
    context = await GetContentIntelligenceContext(
        Repository(ContentIntelligenceContextSource(observations, None, (), ()))
    ).execute(CREATOR_ID, CONTENT_ID)

    assert [
        (item.metric_name, item.latest_value, item.observation_count) for item in context.metrics
    ] == [
        ("views", Decimal("1000"), 1001),
        ("zeta", Decimal("7"), 1),
    ]
