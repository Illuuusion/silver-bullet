from collections.abc import Generator
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.analytics.content_intelligence_context import (
    ContentIntelligenceContext,
    TranscriptEvidenceSummary,
    VisualObservationEvidenceSummary,
)
from app.analytics.performance_evidence import MetricEvidence
from app.api.dependencies import (
    get_capture_content_brief_outcome_snapshot,
    get_latest_content_brief_outcome_snapshot,
)
from app.main import app
from app.planning.content_brief_outcome_snapshots import (
    ContentBriefOutcomeSnapshot,
    ContentBriefOutcomeSnapshotNotFoundError,
    ContentBriefOutcomeSnapshotUnavailableError,
)

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
OTHER_CREATOR_ID = UUID("be63f830-cb39-4513-a1a1-04894b32888c")
BRIEF_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
CONTENT_ID = UUID("341c0635-4ec4-491f-a1d5-6c8a778bf727")
DRAFT_BRIEF_ID = UUID("ac1bb709-94cd-44d6-813a-d341aa9f4b05")
INCONSISTENT_BRIEF_ID = UUID("f3e8ae29-7d07-46bf-b9e5-2733da30bc5f")
NOW = datetime(2026, 9, 9, tzinfo=UTC)


class FakeSnapshots:
    def __init__(self) -> None:
        self.snapshot: ContentBriefOutcomeSnapshot | None = None

    async def execute(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBriefOutcomeSnapshot:
        if creator_id != CREATOR_ID or content_brief_id not in {
            BRIEF_ID,
            DRAFT_BRIEF_ID,
        }:
            raise ContentBriefOutcomeSnapshotNotFoundError
        if content_brief_id == DRAFT_BRIEF_ID:
            raise ContentBriefOutcomeSnapshotUnavailableError
        self.snapshot = snapshot()
        return self.snapshot


class FakeLatest:
    def __init__(self, store: FakeSnapshots) -> None:
        self.store = store

    async def execute(
        self, creator_id: UUID, content_brief_id: UUID
    ) -> ContentBriefOutcomeSnapshot | None:
        return (
            self.store.snapshot
            if creator_id == CREATOR_ID and content_brief_id == BRIEF_ID
            else None
        )


@pytest.fixture
def client() -> Generator[TestClient]:
    store = FakeSnapshots()
    app.dependency_overrides[get_capture_content_brief_outcome_snapshot] = lambda: store
    app.dependency_overrides[get_latest_content_brief_outcome_snapshot] = lambda: FakeLatest(store)
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_outcome_snapshot_create_and_latest_are_safe_and_creator_scoped(client: TestClient) -> None:
    created = request(client, "post")
    latest = request(client, "get")
    foreign = request(client, "post", OTHER_CREATOR_ID)

    assert created.status_code == 201
    assert latest.status_code == 200
    assert created.json()["version"] == 1
    assert created.json()["schema_version"] == "2"
    assert created.json()["metrics"][0]["first_value"] == "10.125"
    assert created.json()["content_intelligence_context"] == {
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
            "included_observation_count": 2,
            "contributing_media_asset_count": 2,
            "observation_kind_counts": {"scene": 2},
        },
    }
    assert foreign.status_code == 404
    for unsafe in (
        '"token":',
        '"secret":',
        '"payload":',
        '"provider":',
        '"storage_key":',
        '"credential":',
        '"vault":',
        '"orm":',
        '"text":',
        '"observation":',
    ):
        assert unsafe not in created.text


def test_capture_rejects_pending_briefs_and_latest_missing_is_not_found(client: TestClient) -> None:
    class Pending:
        async def execute(
            self, creator_id: UUID, content_brief_id: UUID
        ) -> ContentBriefOutcomeSnapshot:
            raise ContentBriefOutcomeSnapshotUnavailableError

    class MissingLatest:
        async def execute(self, creator_id: UUID, content_brief_id: UUID) -> None:
            return None

    app.dependency_overrides[get_capture_content_brief_outcome_snapshot] = lambda: Pending()
    assert request(client, "post").status_code == 409
    app.dependency_overrides[get_latest_content_brief_outcome_snapshot] = lambda: MissingLatest()
    assert request(client, "get").status_code == 404


def test_capture_maps_draft_and_inconsistent_published_briefs_safely(client: TestClient) -> None:
    assert request(client, "post", content_brief_id=DRAFT_BRIEF_ID).status_code == 409
    assert request(client, "post", content_brief_id=INCONSISTENT_BRIEF_ID).status_code == 404


def test_legacy_snapshot_response_has_null_context(client: TestClient) -> None:
    class Legacy:
        async def execute(
            self, creator_id: UUID, content_brief_id: UUID
        ) -> ContentBriefOutcomeSnapshot | None:
            return legacy_snapshot()

    app.dependency_overrides[get_latest_content_brief_outcome_snapshot] = lambda: Legacy()

    response = request(client, "get")

    assert response.status_code == 200
    assert response.json()["schema_version"] == "1"
    assert response.json()["content_intelligence_context"] is None


def snapshot() -> ContentBriefOutcomeSnapshot:
    return ContentBriefOutcomeSnapshot(
        id=UUID("d1172f8e-2cbf-47a2-a327-03c1b1114ff7"),
        creator_id=CREATOR_ID,
        content_brief_id=BRIEF_ID,
        published_content_item_id=CONTENT_ID,
        version=1,
        schema_version="2",
        created_at=NOW,
        metrics=(
            MetricEvidence(
                "views", Decimal("10.125"), NOW, Decimal("12.875"), NOW, Decimal("2.750"), 2
            ),
        ),
        content_intelligence_context=ContentIntelligenceContext(
            CONTENT_ID,
            (),
            None,
            TranscriptEvidenceSummary(2, 12, 8, 3, 4),
            VisualObservationEvidenceSummary(2, 2, {"scene": 2}),
        ),
    )


def legacy_snapshot() -> ContentBriefOutcomeSnapshot:
    return ContentBriefOutcomeSnapshot(
        id=UUID("d1172f8e-2cbf-47a2-a327-03c1b1114ff7"),
        creator_id=CREATOR_ID,
        content_brief_id=BRIEF_ID,
        published_content_item_id=CONTENT_ID,
        version=1,
        schema_version="1",
        created_at=NOW,
        metrics=(),
    )


def request(
    client: TestClient,
    method: str,
    creator_id: UUID = CREATOR_ID,
    content_brief_id: UUID = BRIEF_ID,
) -> Response:
    return cast(
        Response,
        getattr(client, method)(
            f"/api/v1/creator/content-briefs/{content_brief_id}/outcome-snapshots"
            + ("/latest" if method == "get" else ""),
            headers={"X-Development-Creator-Id": str(creator_id)},
        ),
    )
