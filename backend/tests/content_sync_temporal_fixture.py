"""Complete page-sync child registration for deterministic orchestration tests."""

from temporalio import activity

from app.workflows.metric_horizon_collection import (
    COLLECT_METRIC_HORIZON_ACTIVITY,
    GET_METRIC_HORIZON_CONTENT_ACTIVITY,
    CollectMetricHorizonActivityInput,
    CollectMetricHorizonActivityResult,
    MetricHorizonCollectionWorkflowInput,
    MetricHorizonContentActivityResult,
)


@activity.defn(name=GET_METRIC_HORIZON_CONTENT_ACTIVITY)
async def unavailable_horizon_content(
    _: MetricHorizonCollectionWorkflowInput,
) -> MetricHorizonContentActivityResult:
    # These tests exercise page orchestration, without publication-time evidence.
    return MetricHorizonContentActivityResult(published_at=None)


@activity.defn(name=COLLECT_METRIC_HORIZON_ACTIVITY)
async def unexpected_horizon_collection(
    _: CollectMetricHorizonActivityInput,
) -> CollectMetricHorizonActivityResult:
    raise AssertionError("Unavailable publication time must not collect a horizon")
