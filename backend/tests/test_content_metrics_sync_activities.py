import os
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete
from temporalio.exceptions import ApplicationError

from app.content.models import ContentItem, ContentKind
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.social.application.errors import ContentSyncError, OAuthProviderError
from app.social.models import SocialAccount, SocialPlatform
from app.workflows.content_metrics_sync import (
    SyncContentMetricsActivityInput,
    SyncSocialAccountContentMetricsWorkflowInput,
)
from app.workflows.content_metrics_sync_activities import ContentMetricsSyncActivities

CREATOR_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")


class Service:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def execute(self, _: object) -> object:
        raise self.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [ContentSyncError("missing_access_token"), OAuthProviderError("permission_denied")]
)
async def test_metrics_activity_maps_permanent_errors_non_retryable(error: Exception) -> None:
    with pytest.raises(ApplicationError) as caught:
        await ContentMetricsSyncActivities(Service(error)).sync_content_metrics(  # type: ignore[arg-type]
            SyncContentMetricsActivityInput(creator_id=CREATOR_ID, content_item_id=CONTENT_ID)
        )
    assert caught.value.type == "MetricsSyncPermanentError"
    assert caught.value.non_retryable


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["rate_limited", "timeout", "network_failure"])
async def test_metrics_activity_maps_transient_provider_errors_retryable(kind: str) -> None:
    with pytest.raises(ApplicationError) as caught:
        await ContentMetricsSyncActivities(Service(OAuthProviderError(kind))).sync_content_metrics(  # type: ignore[arg-type]
            SyncContentMetricsActivityInput(creator_id=CREATOR_ID, content_item_id=CONTENT_ID)
        )
    assert caught.value.type == "MetricsSyncTransientError"
    assert not caught.value.non_retryable


@pytest.mark.integration
@pytest.mark.asyncio
async def test_metrics_selector_is_creator_scoped_ordered_and_bounded() -> None:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1")
    creator_id, other_creator_id, account_id, other_account_id = uuid4(), uuid4(), uuid4(), uuid4()
    now = datetime.now(UTC)
    async with SessionLocal() as session:
        session.add_all(
            [
                Creator(id=creator_id, display_name="metrics"),
                Creator(id=other_creator_id, display_name="other"),
            ]
        )
        for account, owner in ((account_id, creator_id), (other_account_id, other_creator_id)):
            session.add(
                SocialAccount(
                    id=account,
                    creator_id=owner,
                    platform=SocialPlatform.INSTAGRAM,
                    external_account_id=str(account),
                    raw_payload={},
                    fetched_at=now,
                )
            )
        await session.flush()
        ids = [uuid4(), uuid4(), uuid4()]
        for content_id, published_at, account in (
            (ids[0], now, account_id),
            (ids[1], now, account_id),
            (ids[2], now, other_account_id),
        ):
            session.add(
                ContentItem(
                    id=content_id,
                    social_account_id=account,
                    platform=SocialPlatform.INSTAGRAM,
                    external_content_id=str(content_id),
                    kind=ContentKind.SHORT_VIDEO,
                    raw_payload={},
                    fetched_at=now,
                    published_at=published_at,
                )
            )
        await session.commit()
    try:
        activity_impl = ContentMetricsSyncActivities(Service(ContentSyncError("unused")))  # type: ignore[arg-type]
        selected = await activity_impl.select_content_metrics(
            SyncSocialAccountContentMetricsWorkflowInput(
                creator_id=creator_id, social_account_id=account_id, max_items=1
            )
        )
        assert selected == [min(ids[:2])]
    finally:
        async with SessionLocal() as session:
            await session.execute(
                delete(Creator).where(Creator.id.in_([creator_id, other_creator_id]))
            )
            await session.commit()
        await engine.dispose()
