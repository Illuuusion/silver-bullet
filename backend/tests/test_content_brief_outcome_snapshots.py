from datetime import UTC, datetime
from decimal import Decimal
from types import TracebackType
from typing import cast
from uuid import UUID

import pytest

from app.analytics.content_feature_baselines import ContentFeatureBaseline
from app.analytics.content_intelligence_context import (
    ContentIntelligenceContext,
    ContentIntelligenceContextNotFoundError,
    TranscriptEvidenceSummary,
    VisualObservationEvidenceSummary,
)
from app.analytics.performance_evidence import MetricEvidence
from app.planning.content_brief_outcome_snapshots import (
    CaptureContentBriefOutcomeSnapshot,
    ContentBriefOutcomeSnapshot,
    ContentBriefOutcomeSnapshotNotFoundError,
    ContentBriefOutcomeSnapshotUnavailableError,
    LockedContentBrief,
    evidence_payload,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
BRIEF_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
CONTENT_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
FEATURE_ID = UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727")
NOW = datetime(2026, 9, 9, tzinfo=UTC)


class FakeRepository:
    def __init__(self, brief: LockedContentBrief | None) -> None:
        self.brief = brief
        self.created: list[ContentBriefOutcomeSnapshot] = []
        self.evidence: list[dict[str, object]] = []

    async def lock_published_brief(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> LockedContentBrief | None:
        return self.brief

    async def next_version(self, content_brief_id: UUID) -> int:
        return len(self.created) + 1

    async def create(
        self,
        creator_id: UUID,
        content_brief_id: UUID,
        published_content_item_id: UUID,
        version: int,
        schema_version: str,
        evidence: dict[str, object],
    ) -> ContentBriefOutcomeSnapshot:
        snapshot = ContentBriefOutcomeSnapshot(
            UUID(int=version),
            creator_id,
            content_brief_id,
            published_content_item_id,
            version,
            schema_version,
            (),
            NOW,
        )
        self.created.append(snapshot)
        self.evidence.append(evidence)
        return snapshot


class FakeUow:
    def __init__(self, brief: LockedContentBrief | None) -> None:
        self.content_brief_outcome_snapshots = FakeRepository(brief)
        self.committed = False

    async def __aenter__(self) -> "FakeUow":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True


class FakeContext:
    def __init__(self, missing: bool = False) -> None:
        self.missing = missing
        self.calls: list[tuple[UUID, UUID]] = []

    async def execute(self, creator_id: UUID, content_item_id: UUID) -> ContentIntelligenceContext:
        self.calls.append((creator_id, content_item_id))
        if self.missing:
            raise ContentIntelligenceContextNotFoundError
        return context(content_item_id)


def context(content_item_id: UUID) -> ContentIntelligenceContext:
    return ContentIntelligenceContext(
        content_item_id=content_item_id,
        metrics=(
            MetricEvidence(
                "views",
                Decimal("10.125"),
                NOW,
                Decimal("12.875"),
                NOW,
                Decimal("2.750"),
                2,
            ),
        ),
        latest_feature_baseline=ContentFeatureBaseline(
            FEATURE_ID,
            content_item_id,
            1,
            "1",
            {
                "schema_version": "1",
                "caption_present": True,
                "caption_length": 2,
                "hashtag_count": 0,
                "mention_count": 0,
                "duration_seconds": None,
                "published_at_present": True,
            },
            NOW,
        ),
        transcript_evidence=TranscriptEvidenceSummary(2, 12, 8, 3, 4),
        visual_observation_evidence=VisualObservationEvidenceSummary(
            3,
            2,
            {"cut": 1, "scene": 2},
        ),
    )


@pytest.mark.asyncio
async def test_capture_is_published_only_versions_are_sequential_and_delegates_context() -> None:
    uow = FakeUow(LockedContentBrief("published", CONTENT_ID))
    intelligence_context = FakeContext()
    service = CaptureContentBriefOutcomeSnapshot(intelligence_context, uow)

    first = await service.execute(CREATOR_ID, BRIEF_ID)
    second = await service.execute(CREATOR_ID, BRIEF_ID)

    assert (first.version, second.version, uow.committed) == (1, 2, True)
    assert intelligence_context.calls == [(CREATOR_ID, CONTENT_ID), (CREATOR_ID, CONTENT_ID)]
    assert uow.content_brief_outcome_snapshots.evidence[0] == evidence_payload(context(CONTENT_ID))


@pytest.mark.asyncio
async def test_capture_distinguishes_missing_inconsistent_and_unpublished_briefs() -> None:
    with pytest.raises(ContentBriefOutcomeSnapshotNotFoundError):
        await CaptureContentBriefOutcomeSnapshot(FakeContext(), FakeUow(None)).execute(
            CREATOR_ID, BRIEF_ID
        )
    for status in ("draft", "ready"):
        with pytest.raises(ContentBriefOutcomeSnapshotUnavailableError):
            await CaptureContentBriefOutcomeSnapshot(
                FakeContext(), FakeUow(LockedContentBrief(status, None))
            ).execute(CREATOR_ID, BRIEF_ID)
    with pytest.raises(ContentBriefOutcomeSnapshotNotFoundError):
        await CaptureContentBriefOutcomeSnapshot(
            FakeContext(), FakeUow(LockedContentBrief("published", None))
        ).execute(CREATOR_ID, BRIEF_ID)
    with pytest.raises(ContentBriefOutcomeSnapshotNotFoundError):
        await CaptureContentBriefOutcomeSnapshot(
            FakeContext(missing=True), FakeUow(LockedContentBrief("published", CONTENT_ID))
        ).execute(CREATOR_ID, BRIEF_ID)


def test_snapshot_payload_is_decimal_safe_and_contains_only_safe_context_fields() -> None:
    intelligence_context = context(CONTENT_ID)
    payload = evidence_payload(intelligence_context)
    metrics = cast(list[dict[str, object]], payload["metrics"])
    feature_baseline = intelligence_context.latest_feature_baseline

    assert payload["schema_version"] == "2"
    assert metrics[0]["first_value"] == "10.125"
    assert feature_baseline is not None
    assert payload["content_intelligence_context"] == {
        "published_content_item_id": str(CONTENT_ID),
        "latest_feature_baseline": {
            "id": str(FEATURE_ID),
            "version": 1,
            "schema_version": "1",
            "features": feature_baseline.features,
            "created_at": NOW.isoformat(),
        },
        "transcript_evidence": {
            "included_transcript_count": 2,
            "character_count_total": 12,
            "non_whitespace_character_count_total": 8,
            "line_count_total": 3,
            "whitespace_delimited_token_count_total": 4,
        },
        "visual_observation_evidence": {
            "included_observation_count": 3,
            "contributing_media_asset_count": 2,
            "observation_kind_counts": {"cut": 1, "scene": 2},
        },
    }


def test_snapshot_payload_preserves_null_feature_baseline() -> None:
    intelligence_context = context(CONTENT_ID)
    without_feature = ContentIntelligenceContext(
        content_item_id=intelligence_context.content_item_id,
        metrics=intelligence_context.metrics,
        latest_feature_baseline=None,
        transcript_evidence=intelligence_context.transcript_evidence,
        visual_observation_evidence=intelligence_context.visual_observation_evidence,
    )

    assert evidence_payload(without_feature)["content_intelligence_context"] == {
        "published_content_item_id": str(CONTENT_ID),
        "latest_feature_baseline": None,
        "transcript_evidence": {
            "included_transcript_count": 2,
            "character_count_total": 12,
            "non_whitespace_character_count_total": 8,
            "line_count_total": 3,
            "whitespace_delimited_token_count_total": 4,
        },
        "visual_observation_evidence": {
            "included_observation_count": 3,
            "contributing_media_asset_count": 2,
            "observation_kind_counts": {"cut": 1, "scene": 2},
        },
    }
