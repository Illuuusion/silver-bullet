"""No-network ranking, missingness, pagination and provider cooldown contracts."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from app.api.pilot import local_studio_route
from app.infrastructure.platforms.instagram.oauth import (
    HttpxInstagramHttpClient,
    InstagramOAuthAdapterError,
    retry_after_seconds,
)
from app.social.application.catalog import CatalogMetric, engagement


def test_local_route_allows_only_explicit_note_mutations() -> None:
    for action in ("delete", "restore"):
        path = f"/api/v1/workspace/studio/notes/00000000-0000-0000-0000-000000000001/{action}"
        assert local_studio_route("POST", path)
        assert not local_studio_route("GET", path)


def test_engagement_requires_a_complete_coherent_observation() -> None:
    now = datetime.now(UTC)
    metrics: dict[str, CatalogMetric | None] = {
        name: CatalogMetric(value=str(value), observed_at=now)
        for name, value in {
            "views": 1000,
            "likes": 100,
            "comments": 10,
            "shares": 20,
            "saves": 5,
        }.items()
    }
    assert engagement(metrics) == Decimal("13.5")
    assert engagement({**metrics, "saves": None}) is None
    assert engagement({**metrics, "views": CatalogMetric(value="0", observed_at=now)}) is None
    assert (
        engagement(
            {**metrics, "likes": CatalogMetric(value="100", observed_at=now - timedelta(seconds=1))}
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["120", "Tue, 27 Oct 2099 10:00:00 GMT"])
async def test_rate_limit_does_not_short_retry_and_retains_retry_after(header: str) -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": header}, json={"error": {"code": 4}})

    client = HttpxInstagramHttpClient(timeout_seconds=1, transport=httpx.MockTransport(respond))
    with pytest.raises(InstagramOAuthAdapterError) as error:
        await client.request_json("GET", "https://graph.instagram.com/v25.0/1/media")
    assert calls == 1 and error.value.retry_after is not None and error.value.retry_after >= 120
    assert retry_after_seconds("garbage") is None
    assert retry_after_seconds("-1") is None
