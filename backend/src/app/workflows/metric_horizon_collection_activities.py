"""Activities supporting publication-age metric horizon collection."""

from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from temporalio import activity

from app.content.models import ContentItem, MetricHorizonCollectionAttempt, MetricSnapshot
from app.infrastructure.database import SessionLocal
from app.infrastructure.platforms.instagram.oauth import INSTAGRAM_CANONICAL_METRICS
from app.social.models import SocialAccount
from app.workflows.content_metrics_sync import SyncContentMetricsActivityInput
from app.workflows.content_metrics_sync_activities import ContentMetricsSyncActivities
from app.workflows.metric_horizon_collection import (
    COLLECT_METRIC_HORIZON_ACTIVITY,
    GET_METRIC_HORIZON_CONTENT_ACTIVITY,
    CollectMetricHorizonActivityInput,
    CollectMetricHorizonActivityResult,
    MetricHorizonCollectionWorkflowInput,
    MetricHorizonContentActivityResult,
    horizon_checkpoint_time,
)


class MetricHorizonCollectionActivities:
    def __init__(
        self,
        metrics_activity: ContentMetricsSyncActivities,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._metrics_activity = metrics_activity
        self._now = now or (lambda: datetime.now(UTC))

    @activity.defn(name=GET_METRIC_HORIZON_CONTENT_ACTIVITY)
    async def get_metric_horizon_content(
        self, data: MetricHorizonCollectionWorkflowInput
    ) -> MetricHorizonContentActivityResult:
        async with SessionLocal() as session:
            published_at = await session.scalar(
                select(ContentItem.published_at)
                .join(SocialAccount)
                .where(
                    ContentItem.id == data.content_item_id,
                    SocialAccount.creator_id == data.creator_id,
                )
            )
        return MetricHorizonContentActivityResult(published_at=published_at)

    @activity.defn(name=COLLECT_METRIC_HORIZON_ACTIVITY)
    async def collect_metric_horizon(
        self, data: CollectMetricHorizonActivityInput
    ) -> CollectMetricHorizonActivityResult:
        now = self._now()
        if now > data.deadline:
            return CollectMetricHorizonActivityResult(attempted=False, metrics_persisted=0)
        async with SessionLocal() as session:
            published_at = await session.scalar(
                select(ContentItem.published_at)
                .join(SocialAccount)
                .where(
                    ContentItem.id == data.content_item_id,
                    SocialAccount.creator_id == data.creator_id,
                )
            )
            if published_at is None:
                return CollectMetricHorizonActivityResult(attempted=False, metrics_persisted=0)
            target = horizon_checkpoint_time(published_at, data.horizon)
            eligible_metric_names = set(
                (
                    await session.scalars(
                        select(MetricSnapshot.metric_name).where(
                            MetricSnapshot.content_item_id == data.content_item_id,
                            MetricSnapshot.observed_at >= target,
                            MetricSnapshot.observed_at <= data.deadline,
                        )
                    )
                ).all()
            )
        required_metric_names = set(INSTAGRAM_CANONICAL_METRICS.values())
        if required_metric_names <= eligible_metric_names:
            return CollectMetricHorizonActivityResult(attempted=False, metrics_persisted=0)
        if self._now() > data.deadline:
            return CollectMetricHorizonActivityResult(attempted=False, metrics_persisted=0)
        if not await self._claim_attempt(data):
            return CollectMetricHorizonActivityResult(attempted=False, metrics_persisted=0)
        if self._now() > data.deadline:
            return CollectMetricHorizonActivityResult(attempted=False, metrics_persisted=0)
        result = await self._metrics_activity.sync_content_metrics(
            SyncContentMetricsActivityInput(
                creator_id=data.creator_id, content_item_id=data.content_item_id
            )
        )
        return CollectMetricHorizonActivityResult(
            attempted=True, metrics_persisted=result.metrics_persisted
        )

    async def _claim_attempt(self, data: CollectMetricHorizonActivityInput) -> bool:
        async with SessionLocal() as session:
            session.add(
                MetricHorizonCollectionAttempt(
                    content_item_id=data.content_item_id,
                    horizon=data.horizon.value,
                    attempted_at=self._now(),
                )
            )
            try:
                await session.commit()
            except IntegrityError as error:
                await session.rollback()
                constraint_name = getattr(
                    getattr(error.orig, "diag", None), "constraint_name", None
                )
                if constraint_name == "metric_horizon_collection_attempt_identity":
                    return False
                raise
        return True
