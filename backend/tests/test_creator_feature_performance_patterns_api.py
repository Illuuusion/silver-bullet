from collections.abc import Generator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.analytics.creator_feature_performance_patterns import (
    CREATOR_FEATURE_PERFORMANCE_ANALYSIS_VERSION,
    CREATOR_FEATURE_PERFORMANCE_PATTERN_SCHEMA_VERSION,
    CreatorFeaturePerformancePatternNotFoundError,
    CreatorFeaturePerformancePatterns,
    FeaturePerformancePattern,
    PatternGroup,
)
from app.api.dependencies import (
    get_build_creator_feature_performance_patterns,
    get_latest_creator_feature_performance_patterns,
)
from app.main import app

CREATOR_ID = UUID("d0000000-0000-4000-8000-000000000001")
OTHER_CREATOR_ID = UUID("d0000000-0000-4000-8000-000000000002")
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _artifact() -> CreatorFeaturePerformancePatterns:
    pattern = FeaturePerformancePattern(
        "duration_ms",
        ("3",),
        "views",
        "median_split",
        Decimal("1000"),
        PatternGroup("lower_than_median", 2, Decimal("10")),
        PatternGroup("at_or_above_median", 2, Decimal("20")),
        "usable",
        Decimal("10"),
        Decimal("1"),
        "group_b_higher",
    )
    return CreatorFeaturePerformancePatterns(
        uuid4(),
        CREATOR_ID,
        1,
        CREATOR_FEATURE_PERFORMANCE_PATTERN_SCHEMA_VERSION,
        CREATOR_FEATURE_PERFORMANCE_ANALYSIS_VERSION,
        (pattern,),
        {},
        NOW,
    )


class _Service:
    def __init__(self, artifact: CreatorFeaturePerformancePatterns) -> None:
        self._artifact = artifact

    async def execute(self, creator_id: UUID) -> CreatorFeaturePerformancePatterns:
        if creator_id != CREATOR_ID:
            raise CreatorFeaturePerformancePatternNotFoundError
        return self._artifact


@pytest.fixture
def client() -> Generator[TestClient]:
    artifact = _artifact()
    app.dependency_overrides[get_build_creator_feature_performance_patterns] = lambda: _Service(
        artifact
    )
    app.dependency_overrides[get_latest_creator_feature_performance_patterns] = lambda: _Service(
        artifact
    )
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_creator_feature_performance_pattern_api_is_typed_and_creator_scoped(
    client: TestClient,
) -> None:
    headers = {"X-Development-Creator-Id": str(CREATOR_ID)}
    test_client: Any = client
    created = cast(
        Response,
        test_client.post("/api/v1/creator/feature-performance-patterns", headers=headers),
    )
    latest = cast(
        Response,
        test_client.get("/api/v1/creator/feature-performance-patterns/latest", headers=headers),
    )
    foreign = cast(
        Response,
        test_client.get(
            "/api/v1/creator/feature-performance-patterns/latest",
            headers={"X-Development-Creator-Id": str(OTHER_CREATOR_ID)},
        ),
    )

    assert created.status_code == 201
    assert latest.status_code == 200
    assert foreign.status_code == 404
    payload = created.json()
    assert payload["analysis_version"] == "creator-feature-performance-v1"
    assert payload["patterns"][0]["group_a"]["median_performance"] == "10"
    for forbidden in ("raw_payload", "provider", "storage_key", "secret", "token"):
        assert forbidden not in created.text
