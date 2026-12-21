from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from app.social.application.read import CanonicalReadService
from app.social.application.read_dtos import ReadContentItem, ReadMetricSnapshot, ReadSocialAccount

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
ACCOUNT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")
CONTENT_ID = UUID("eaafba1a-65da-4431-84c0-82b3b4551d30")
NOW = datetime(2026, 9, 7, tzinfo=UTC)


class FakeReadRepository:
    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []

    async def list_social_accounts(self, creator_id: UUID) -> tuple[ReadSocialAccount, ...]:
        self.calls.append(("accounts", creator_id))
        return (
            ReadSocialAccount(
                id=ACCOUNT_ID,
                provider="instagram",
                provider_account_id="account-1",
                handle="creator",
                display_name="Creator",
                account_type="CREATOR",
                created_at=NOW,
                updated_at=NOW,
            ),
        )

    async def list_content(
        self, creator_id: UUID, account_id: UUID, limit: int, offset: int
    ) -> tuple[ReadContentItem, ...]:
        self.calls.append(("content", creator_id, account_id, limit, offset))
        return (
            ReadContentItem(
                id=CONTENT_ID,
                provider_content_id="reel-1",
                kind="short_video",
                caption=None,
                permalink=None,
                published_at=NOW,
                duration_seconds=Decimal("12"),
                created_at=NOW,
                updated_at=NOW,
            ),
        )

    async def list_metrics(
        self, creator_id: UUID, content_id: UUID, metric_name: str | None
    ) -> tuple[ReadMetricSnapshot, ...]:
        self.calls.append(("metrics", creator_id, content_id, metric_name))
        return (
            ReadMetricSnapshot(metric_name="views", metric_value=Decimal("100"), observed_at=NOW),
        )


@pytest.mark.asyncio
async def test_canonical_read_service_delegates_bounded_safe_queries() -> None:
    repository = FakeReadRepository()
    service = CanonicalReadService(repository)

    accounts = await service.list_social_accounts(CREATOR_ID)
    content = await service.list_content(CREATOR_ID, ACCOUNT_ID, 25, 0)
    metrics = await service.list_metrics(CREATOR_ID, CONTENT_ID, "views")

    assert accounts[0].provider_account_id == "account-1"
    assert content[0].provider_content_id == "reel-1"
    assert metrics[0].metric_name == "views"
    assert repository.calls == [
        ("accounts", CREATOR_ID),
        ("content", CREATOR_ID, ACCOUNT_ID, 25, 0),
        ("metrics", CREATOR_ID, CONTENT_ID, "views"),
    ]
