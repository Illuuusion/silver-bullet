"""Activity adapters for bounded canonical metrics synchronization."""

from uuid import UUID

from sqlalchemy import select
from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.content.models import ContentItem, ContentKind
from app.infrastructure.database import SessionLocal
from app.social.application.errors import ContentSyncError, OAuthProviderError
from app.social.application.metrics import SyncContentMetrics
from app.social.application.metrics_dtos import SyncContentMetricsInput
from app.social.models import SocialAccount
from app.workflows.content_metrics_sync import (
    SELECT_CONTENT_METRICS_ACTIVITY,
    SYNC_CONTENT_METRICS_ACTIVITY,
    SyncContentMetricsActivityInput,
    SyncContentMetricsActivityResult,
    SyncSocialAccountContentMetricsWorkflowInput,
)


class ContentMetricsSyncActivities:
    def __init__(self, service: SyncContentMetrics) -> None:
        self._service = service

    @activity.defn(name=SELECT_CONTENT_METRICS_ACTIVITY)
    async def select_content_metrics(
        self, data: SyncSocialAccountContentMetricsWorkflowInput
    ) -> list[UUID]:
        async with SessionLocal() as session:
            return list(
                (
                    await session.scalars(
                        select(ContentItem.id)
                        .join(SocialAccount, SocialAccount.id == ContentItem.social_account_id)
                        .where(
                            ContentItem.social_account_id == data.social_account_id,
                            SocialAccount.creator_id == data.creator_id,
                            ContentItem.kind == ContentKind.SHORT_VIDEO,
                        )
                        .order_by(ContentItem.published_at.desc(), ContentItem.id)
                        .limit(data.max_items)
                    )
                ).all()
            )

    @activity.defn(name=SYNC_CONTENT_METRICS_ACTIVITY)
    async def sync_content_metrics(
        self, data: SyncContentMetricsActivityInput
    ) -> SyncContentMetricsActivityResult:
        try:
            result = await self._service.execute(
                SyncContentMetricsInput(
                    creator_id=data.creator_id, content_item_id=data.content_item_id
                )
            )
        except ContentSyncError:
            raise ApplicationError(
                "Metrics sync cannot proceed",
                type="MetricsSyncPermanentError",
                non_retryable=True,
            ) from None
        except OAuthProviderError as error:
            if not error.retryable:
                raise ApplicationError(
                    "Metrics provider rejected request",
                    type="MetricsSyncPermanentError",
                    non_retryable=True,
                ) from None
            raise ApplicationError(
                "Metrics provider temporarily unavailable", type="MetricsSyncTransientError"
            ) from None
        return SyncContentMetricsActivityResult(
            content_item_id=result.content_item_id, metrics_persisted=len(result.metrics)
        )
